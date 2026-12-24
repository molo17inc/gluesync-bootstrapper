# Copyright notice

This program is part of Gluesync.

Bootstrapper is dual-licensed under the following licenses:

1. GNU General Public License (GPL) Version 3
    You may use, modify, and distribute this software under the terms of the GPL v3.
    See the LICENSE-GPL file or <http://www.gnu.org/licenses/gpl-3.0.html> for details.
    This option is available at no cost, but any derivative works must also be licensed under GPL v3.

2. MOLO17 Commercial License
    Alternatively, you may use this software under the MOLO17 Commercial License,
    which includes a warranty and permits proprietary use. Contact MOLO17 at <info@molo17.com>
    for licensing terms and conditions.

You must choose one of these licenses to use this software. Using this software implies
acceptance of one of these licenses. See the accompanying LICENSE files or contact
MOLO17 for more information.

Copyright (C) 2025 MOLO17. All rights reserved.

# Gluesync Bootstrapper

Gluesync Bootstrapper is a configuration tool for setting up database schema mappings between source and target systems in an automated way, bypassing the need to manually configure entities in the Gluesync CoreHub Web UI. It allows you to define table structures, column mappings, and connection properties using YAML configuration files, enabling precise control over how data is transferred and transformed across different database systems.

## Features

- **Real-time data synchronization**: Between source and target databases
- **Transactions Auditing**: Automated end-to-end tracking of data movement (records processed, duration, metrics) into a dedicated audit table
- **Support for multiple database systems**: MS SQL Server, Couchbase, FTP/FTPS/SFTP/WebDAV/SMB/NFS file storage, etc.
- Configurable filtering and transformation rules
- Customizable document key generation
- Flexible polling intervals and batch processing
- TTL (Time To Live) management for target documents
- Type-safe column mapping and transformation
- Automated scheduling for entities and pipelines via Chronos integration

## Configuration

### Basic Structure

The configuration consists of two main parts:

1. Schema configuration (`table-list-template.yaml`)
2. Agent configuration (`config.json`)
3. Schedule configuration (integrated within the `table-list-template.yaml`)

### Schema Configuration

The schema configuration defines how tables should be synchronized and transformed. Example:

```yaml
dbo: # Source schema
  target: public # Target schema
  customProperties: # Custom properties for both source and target
    source: # Source custom properties
      maxItemsCountPerIteration: 1000
      pollingIntervalMilliseconds: 100
    target: # Target custom properties
      ttlValue: 10000000
  # Pipeline-level schedules (optional)
  schedules:
    - name: "Daily pipeline startup"
      description: "Start the entire pipeline every weekday morning"
      task_type: "pipeline_start"  # pipeline_start, pipeline_stop, pipeline_snapshot
      schedule:
        days_of_week: ["monday", "tuesday", "wednesday", "thursday", "friday"]
        hour: 7
        minute: 0
      enabled: true
  tables: # Tables to be synchronized
    whitelist: # Allowed tables to be synchronized, empty list means all tables
      - DRIVERS
      - VEHICLES
    blacklist: # Forbidden tables to be synchronized, empty list means no restrictions
      - TEST
```

#### Table Configuration

Each table can be configured with:

- Primary keys
- Custom document keys
- Column mappings with types
- Filtering rules for data synchronization
- Snapshot delete filtering rules
- Custom properties

Example table configuration with typed columns:

```yaml
DRIVERS:
  keys: 
    - ID
  documentKey:
    prefix: "TESTPREFIX"
    suffix: "TESTSUFFIX"
    separator: "-"
    keys: 
      - ID
      - LAST_NAME
  name: drivers
  columns:
    - FIRST_NAME: "FIRST_NAME"
    - LAST_NAME: "LAST_NAME"
    - AGE: "AGE"
    - EMAIL: "EMAIL"
  # Entity-level schedules (optional)
  schedules:
    - name: "Daily data snapshot"
      description: "Create snapshot of data daily at midnight"
      task_type: "entity_snapshot"  # entity_start, entity_stop, entity_snapshot
      cron_expression: "0 0 * * *"  # Every day at midnight
      enabled: true
  
  # User Defined Functions (UDF) configuration (optional)
  customProperties:
    target:
      udf:  # Define UDFs to be applied to this table
        - name: "UPPERCASE_NAMES"  # Name of the UDF function (must match the filename without extension)
          type: "Java"  # Currently supports Java or Kotlin
  
  # Filter configuration for data synchronization
  filter:
    clauses:
      - column: "STATUS"
        type: "string"
        operation: "Equal"
        value: "ACTIVE"
  
  # Snapshot delete filter - controls which records are deleted during snapshot
  snapshotDeleteFilter:
    clauses:
      - column: "STATUS"
        type: "string"
        operation: "NotEqual"
        value: "ARCHIVED"
  
  # Snapshot write method - controls how records are written during snapshot
  # UPSERT: Update existing records or insert new ones (default)
  # INSERT: Only insert new records, skip existing ones
  snapshotWriteMethod: "UPSERT"

  # Example with TTL and UDF combined
  customProperties:
    target:
      ttlValue: 20000000  # TTL in milliseconds
      udf:
        - name: "FORMAT_PHONE"
          type: "Kotlin"
```

The column configuration supports:

- Source column name as the key
- Target column name via the `name` property
- Column type via the `type` property
- Automatic type mapping between different database systems

#### Column relations and keys (Gluesync 2.3)

Gluesync 2.3 maps columns with arrows: a source column can feed several target columns, several source
columns can feed one target column, and a column can be read and never written, or written and never
read. The explicit column form expresses each of them; every form the bootstrapper accepted before keeps
its meaning (an absent or `null` `target` is the source name, `- SRC: tgt` is one to one).

```yaml
CUSTOMERS:
  name: customers
  keys: [ID]                       # source keys: leave out when the source table has a primary key
  # targetKeys: [...]              # target keys that are not the ones the target inherits (rarely needed)
  columns:
    - ID: id                                   # 1:1
    - source: [FIRST_NAME, LAST_NAME]          # N:1, needs a custom field function or the entity's UDF
      target: full_name
      expression:
        type: CustomFn
        functionName: concat
        arguments:
          - {type: SourceColumnArg, name: FIRST_NAME}
          - {type: SourceColumnArg, name: LAST_NAME}
    - source: PHONE                            # 1:N: one row per target with the same source;
      target: phone_home                       # each target gets a copy of the source value
    - source: PHONE                            # unless a custom field function writes it
      target: phone_work
    - source: INTERNAL_NOTE                    # 1:null: read, never written
      target: []
    - target: ingest_ts                        # null:1: produced by its field function (or the UDF);
      type: timestamp                          # the column has to exist on the target table
      expression:
        type: LocalTs
```

On a Gluesync 2.3 CoreHub every entity the bootstrapper saves is checked by its mapping rules before it is
stored, and the bootstrapper applies the same rules first, so that a table they refuse is skipped with the
table and the rule in the log while the other entities are created:

- A table with a primary key is keyed on it: `keys:` may be left out, and `keys:` that name other columns
  are refused. A source without a primary key whose target has one takes as keys the source columns that
  feed the target's primary key. Otherwise `keys:` names the source keys, and the targets they feed are the
  target keys. A MongoDB (or other NoSQL) source declares no primary key: name the key column, usually
  `_id`, in `keys:`.
- While the target table has its own primary key, a source key column feeds only target key columns: one
  matched by name onto another column is left unlinked (with a warning), one a row links there is refused.
- A target primary key that no source column feeds (an identity or a default column) needs a row
  `{target: <column>, expression: ...}` with a field function that produces its value, or the entity's UDF.
- A fixed or technical field function (`Static*`, `LocalTs`, `LocalDate`, `TsOff`, `RecordID`) gives its
  column a value of its own, so it belongs on a `{target, expression}` row, not on a row with a `source`.
- A target column is named by one row only (several sources onto it are written as one `source: [...]` row),
  and several sources onto several targets is not supported.

A CoreHub older than 2.3 stores only one source column per target column: the forms above that need more
(`source: [...]`, a source repeated over rows, `target: []`, `targetKeys`) are refused for it before any
request, and the other forms are sent as they always were. The export writes these forms only for entities
of a 2.3 CoreHub.

On a 2.3 CoreHub each table of a MultiTable chain (`chainId`) follows the same rules and takes the same forms
as a table of its own, and its target table is the one `name` gives. A chain is refused as a whole, naming the
table and the rule. The source of a chain keeps every column of its tables: a column no row names is read and
never written.

### Entity Naming

Entities created in CoreHub from this YAML are named automatically:

- Single-table entities: `entityName = "<source_schema>.<tableKey>"`
- MultiTable (chained) entities: `entityName = "<source_schema>.<firstTableKeyInChain>"`

You do *not* declare `entityName` explicitly in the YAML.

- The mapping key under `tables.custom` (for example `DRIVERS:` or `VEHICLES:`) is the **source table name** and becomes the tail of the entity name.
- The optional `name:` field inside the table config controls the **target** table/collection name, not the entity name itself.

Example:

```yaml
dbo:
  target: dbo
  tables:
    custom:
      DRIVERS:
        name: drivers
```

Produces:

- Source table: `dbo.DRIVERS`
- Target table/collection: `dbo.drivers`
- CoreHub entity name: `dbo.DRIVERS`

### Groups and group metadata

At the top level you can define a `groups` section that documents group metadata:

```yaml
groups:
  sales:
    description: "Sales entities group"
    color: "#ffabc058"
```

- Keys under `groups` (for example `sales`) are **group names**.
- Table-level `groupId` fields (for example `groupId: "sales"`) tell the bootstrapper which group each entity belongs to.
- When creating **new** groups in CoreHub, `create_all_entities.py` uses the `groups` section (if present) to set the group `description` and `color`.
- If a group with the same name already exists in CoreHub, it is reused and its existing metadata is not overwritten.

The exporter scripts (`export_template_from_corehub.py`, `export_all_pipelines.py`) populate this section from CoreHub when generating backup YAML files.

## Snapshot Delete Filter

The `snapshotDeleteFilter` configuration controls which records are deleted from the target during snapshot synchronization operations. This is particularly useful when you want to preserve certain records in the target system that meet specific criteria, even if they're no longer present in the source.

### How It Works

During a snapshot operation, Gluesync normally deletes all records in the target that don't exist in the source. The `snapshotDeleteFilter` modifies this behavior by excluding records that match the filter criteria from deletion.

### Configuration

The filter is configured using a `clauses` array, where each clause specifies:

- `column`: The name of the column to filter on
- `type`: The data type of the column (string, number, boolean, date)
- `operation`: The comparison operation to perform
- `value`: The value to compare against

### Supported Operations

For string columns:

- `Equal`: Exact match
- `NotEqual`: Does not match
- `Contains`: Contains substring
- `NotContains`: Does not contain substring
- `StartsWith`: Starts with prefix
- `EndsWith`: Ends with suffix

For numeric columns:

- `Equal`: Equals
- `NotEqual`: Not equals
- `Greater`: Greater than
- `GreaterEqual`: Greater than or equal
- `Lower`: Less than
- `LowerEqual`: Less than or equal

Aliases also accepted (YAML ``operation`` or ``operator``): `=`, `eq`, `Equals`,
`<` / `lt` / `LessThan` → `Lower`, `<=` / `lte` / `LessThanOrEqual` → `LowerEqual`,
`>` / `gt` / `GreaterThan` → `Greater`, `>=` / `gte` / `GreaterThanOrEqual` → `GreaterEqual`.

For boolean columns:

- `Equal`: True or False
- `NotEqual`: Opposite of the specified value

For date columns:

- `Equal`: Exact date match
- `NotEqual`: Not the specified date
- `Before`: Before the specified date
- `After`: After the specified date

### Examples

#### Example 1: Preserve Archived Records

Don't delete records marked as ARCHIVED:

```yaml
snapshotDeleteFilter:
  clauses:
    - column: "STATUS"
      type: "string"
      operation: "Equal"
      value: "ARCHIVED"
```

#### Example 2: Preserve Records Modified After a Date

Keep records modified after January 1, 2024:

```yaml
snapshotDeleteFilter:
  clauses:
    - column: "LAST_MODIFIED"
      type: "date"
      operation: "After"
      value: "2024-01-01"
```

#### Example 3: Multiple Conditions (AND logic)

Preserve records that are both archived AND have high priority:

```yaml
snapshotDeleteFilter:
  clauses:
    - column: "STATUS"
      type: "string"
      operation: "Equal"
      value: "ARCHIVED"
    - column: "PRIORITY"
      type: "number"
      operation: "Greater"
      value: 5
```

### Use Cases

1. **Soft Deletes**: Preserve soft-deleted records in the target system
2. **Historical Data**: Keep historical records that no longer exist in the source
3. **Audit Trail**: Maintain audit records for compliance
4. **Data Archiving**: Preserve archived data while syncing active records
5. **Partial Sync**: Only sync and delete records within a specific date range

## Snapshot Write Method

The `snapshotWriteMethod` configuration controls how records are written to the target during snapshot synchronization operations.

### Available Methods

- **UPSERT** (default): Updates existing records if they exist, otherwise inserts new ones. This ensures the target is an exact mirror of the source.
- **INSERT**: Only inserts new records that don't exist in the target. Existing records are not updated.

### Configuration

Set the `snapshotWriteMethod` at the entity/table level in your YAML configuration:

```yaml
DRIVERS:
  keys: [ID]
  snapshotWriteMethod: "UPSERT"  # Default behavior
  
VEHICLES:
  keys: [VEHICLE_ID]
  snapshotWriteMethod: "INSERT"  # Only add new vehicles, don't update existing
```

### Use Cases

#### UPSERT Mode (Default)

Best for:

- **Full synchronization**: Keep target as an exact copy of source
- **Master data management**: Ensure all changes are propagated
- **Real-time replication**: Maintain consistency between systems

#### INSERT Mode

Best for:

- **Append-only logs**: Historical records that should never be modified
- **Audit trails**: Preserve original entries without updates
- **Time-series data**: Add new data points without changing historical values
- **Incremental loading**: When you only want to add new records

### Interaction with Snapshot Delete Filter

The `snapshotWriteMethod` works in conjunction with `snapshotDeleteFilter`:
- `snapshotWriteMethod` controls HOW records are written (UPSERT vs INSERT)
- `snapshotDeleteFilter` controls WHICH records are preserved from deletion

Example combining both:

```yaml
ORDERS:
  keys: [ORDER_ID]
  # Only insert new orders, don't update existing ones
  snapshotWriteMethod: "INSERT"
  # Don't delete completed orders during snapshot
  snapshotDeleteFilter:
    clauses:
      - column: "STATUS"
        type: "string"
        operation: "Equal"
        value: "COMPLETED"
```

## User Defined Functions (UDFs)

Gluesync supports User Defined Functions (UDFs) for custom data transformation during synchronization. UDFs can be written in Java or Kotlin and are automatically compiled and deployed when entities are created.

### UDF Configuration

UDFs are configured at the table level in the YAML configuration. Each UDF requires:

- `name`: The name of the UDF function (must match the filename without extension)
- `type`: The programming language (Java or Kotlin)

Example configuration:

```yaml
customProperties:
  target:
    udf:
      - name: "UPPERCASE_NAMES"
        type: "Java"
      - name: "FORMAT_PHONE"
        type: "Kotlin"
```

### UDF File Structure

UDF source files should be placed in a directory specified by the `UDF_PATH` environment variable (defaults to current directory). The file must be named exactly as the UDF name with the appropriate extension:

- Java: `.java`
- Kotlin: `.kt`

The class name must match the UDF name. Gluesync calls its `onChange` method for every row (INSERT, UPDATE, DELETE, and while performing the Snapshot task); `isSnapshot` is `true` when the row comes from the snapshot and `false` when it comes from CDC.

Example for `UPPERCASE_NAMES.java`:

```java
import java.util.Map;
import kotlin.Pair;
import com.molo17.gluesync.commons.model.api.MappingFunctionOperation;
import org.slf4j.Logger;

public class UPPERCASE_NAMES {
    public Pair<MappingFunctionOperation, Map<String, Object>> onChange(Map<String, Object> newValues, Map<String, Object> oldValues, MappingFunctionOperation operation, boolean isSnapshot, Logger logger) {
        Object name = newValues.get("NAME");
        if (operation != MappingFunctionOperation.Delete && name != null) {
            newValues.put("NAME", name.toString().toUpperCase());
        }
        return new Pair<>(operation, newValues);
    }
}
```

Example for `FORMAT_PHONE.kt`:

```kotlin
import com.molo17.gluesync.commons.model.api.MappingFunctionOperation
import org.slf4j.Logger

class FORMAT_PHONE {
    fun onChange(newValues: Map<String, Any?>, oldValues: Map<String, Any?>, operation: MappingFunctionOperation, isSnapshot: Boolean, logger: Logger): Pair<MappingFunctionOperation, Map<String, Any?>?> {
        val phone = newValues["PHONE"]?.toString()?.filter { it.isDigit() }
        return operation to newValues + ("PHONE" to phone)
    }
}
```

#### The `isSnapshot` parameter (Gluesync 2.3)

`isSnapshot` was added to `onChange` in Gluesync 2.3, right before the logger. A 2.3 CoreHub refuses to compile a UDF written for the previous signature `onChange(newValues, oldValues, operation, logger)`, and a CoreHub before 2.3 cannot call one written for the new signature. The bootstrapper reads the CoreHub version (`GET /version`) and, before compiling, adapts the `onChange` declaration of every UDF it deploys (from `UDF_PATH`, an import package, or a duplicated pipeline):

- CoreHub 2.3 or later (or a version that cannot be read): `boolean isSnapshot` / `isSnapshot: Boolean` is inserted before the logger parameter. Only the declaration changes; calls, comments and strings are left alone.
- CoreHub before 2.3: the parameter is removed again.

The bootstrapper stops with an error, and compiles nothing, when it cannot adapt a UDF safely:

- a UDF on the previous signature that already has its own variable named `isSnapshot` (a field or property of the class, or a variable used in the body of `onChange`). Rename the variable. Parameters and locals of other methods, such as a helper `tag(Map<String, Object> values, boolean isSnapshot)`, are fine;
- a UDF that reads `isSnapshot` but is deployed to a CoreHub before 2.3.

UDFs already deployed on a CoreHub are migrated by the CoreHub itself when it starts on 2.3.

### Function Collection (Gluesync 2.3.0.0+)

A pipeline's function collection is a set of Java sources whose `@GsFunction` methods every UDF and every Custom Field Function (`expression.type: CustomFn`) of the pipeline can call. The target agent refuses an entity whose `CustomFn` names a function the installed collection does not export, so the collection is part of a backup:

- **Backup / export**: the Automator writes the collection under `function-collection/` next to the YAML (`pipeline_<id>/function-collection/` in a ZIP of several pipelines). A pipeline without a collection (or a CoreHub before 2.3) writes nothing. A collection that cannot be read fails a single-pipeline export; an all-pipelines backup lists it in `function-collection-errors.txt`.
- **Restore / import**: before any UDF is compiled and any entity is saved, the collection of the ZIP is published on the target pipeline and installed. A collection the pipeline already has with identical sources is only installed. A running publication (409) is waited for; a collection CoreHub refuses stops the restore of that pipeline, listing the compiler, UDF and binding findings. Set `FUNCTION_COLLECTION_PUBLICATION_TIMEOUT_SECONDS` (default 1800) and `FUNCTION_COLLECTION_POLL_SECONDS` (default 2) to tune the wait.
- **Standalone runs**: `FUNCTION_COLLECTION_PATH` names a folder of sources to publish before the entities are created; otherwise a `function-collection/` folder next to the YAML (or under `UDF_PATH`) is used.
- **Pre-flight check**: on a CoreHub 2.3 or later, a YAML with `CustomFn` columns is checked against the functions the pipeline's installed collection exports. A function the installed collection does not export fails that table before any request, naming the table, column and function. While no collection is installed CoreHub accepts the entity (one may be published later), so the bootstrapper only logs a warning naming the table, columns and functions; the entity fails on every row until the collection is restored or published. Backups made with an Automator older than this release do not contain the collection.

### Docker Integration

When running in a Docker container:

1. Mount your UDF source directory to `/opt/udfs` in the container
2. Set `UDF_PATH` environment variable if using a different path

Example docker-compose.yml:

```yaml
services:
  gluesync-bootstrapper:
    environment:
      - UDF_PATH=/opt/udfs
    volumes:
      - ./my-udfs:/opt/udfs
```

### Logging

UDF processing logs are written to the standard log file with `UDF` prefix. Look for entries like:

```log
[UDF] Compiling UDF: UPPERCASE_NAMES (Java) from /opt/udfs/UPPERCASE_NAMES.java
[UDF] Successfully compiled UDF: UPPERCASE_NAMES
```

### Best Practices

1. **Naming Conventions**:
   - Use UPPERCASE_UNDERSCORE for UDF names to match database naming conventions
   - Keep UDF names descriptive but concise
   - Match the class name exactly to the UDF name in the configuration

2. **Error Handling**:
   - Always handle null inputs in your UDFs
   - Include input validation for type safety
   - Use try-catch blocks for operations that might fail

3. **Performance**:
   - Keep UDFs lightweight as they're executed for each row
   - Avoid complex computations or external service calls in UDFs
   - Consider caching expensive operations when possible

4. **Testing**:
   - Test UDFs thoroughly before deployment
   - Include edge cases in your tests (null values, empty strings, etc.)
   - Verify behavior with different input types

### Agent Configuration

The agent configuration defines the connection details for source and target databases. Example:

```json
{
  "agents": [
    {
      "agentType": "SOURCE",
      "agentTag": "mssql-ct",
      "hostCredentials": {
        "connectionName": "MS SQL Server source",
        "host": "localhost",
        "port": 1433,
        "databaseName": "demo"
      }
    },
    {
      "agentType": "TARGET",
      "agentTag": "universal-file-store-agent",
      "hostCredentials": {
        "connectionName": "FTP target",
        "host": "ftp.example.com",
        "port": 21,
        "username": "ftpuser",
        "password": "ftppass",
        "protocol": "FTP",
        "enableTls": false,
        "customPath": "/data/exports",
        "fileType": "Parquet"
      }
    }
  ]
}
```

### Universal file store agent

The bootstrapper supports configuring the **Universal file store agent** as a target. This agent enables replication to network file storage endpoints using protocols such as FTP, FTPS, SFTP, WebDAV, SMB, and NFS.

#### Supported protocols

| Protocol | Default port | Description |
| :--- | :--- | :--- |
| FTP | 21 | Standard File Transfer Protocol |
| FTPS | 990 | FTP over implicit TLS |
| SFTP | 22 | SSH File Transfer Protocol |
| WebDAV | 80 | Web-based Distributed Authoring and Versioning |
| WebDAVS | 443 | WebDAV over HTTPS |
| SMB / CIFS | 445 | Server Message Block file sharing |
| NFS | 2049 | Network File System |

#### Supported file formats

| Format | Description |
| :--- | :--- |
| Parquet | Columnar storage optimized for analytics (default) |
| JSON | Line-delimited JSON records |
| CSV | Comma-separated values |

#### Configuration example

```json
{
  "agentType": "TARGET",
  "agentTag": "universal-file-store-agent",
  "hostCredentials": {
    "connectionName": "FTP target",
    "host": "ftp.example.com",
    "port": 21,
    "username": "ftpuser",
    "password": "ftppass",
    "protocol": "FTP",
    "enableTls": false,
    "customPath": "/data/exports",
    "fileType": "Parquet"
  }
}
```

#### Connection fields

- `protocol`: The file transfer protocol. Options: `FTP`, `FTPS`, `SFTP`, `WebDAV`, `WebDAVS`, `SMB`, `NFS`.
- `enableTls`: Enable secure transport. Defaults to `false`.
- `customPath`: Remote root directory for file output. Defaults to `/`.
- `fileType`: Output file format. Options: `Parquet`, `JSON`, `CSV`. Defaults to `Parquet`.

### HTTP Target agent (Courier outbound)

The bootstrapper supports the **HTTP Target agent** (`agentTag: "courier-agent"`) as a target. The agent turns every row emitted by the pipeline into one HTTP call toward an external REST API. The calls are described by **Courier** definitions stored in CoreHub: a *collection* (base URL + authentication) that groups *endpoints* (HTTP verb, path template, headers and *bindings*). CoreHub exposes them to the pipeline through discovery as schema = collection, table = endpoint, column = binding, so the usual YAML table configuration applies: the `columns` mapping of a table maps source columns onto binding names.

The HTTP Target runs inside CoreHub and reads Courier from it directly, so `hostCredentials` needs nothing but a `connectionName`.

#### Configuration example

```json
{
  "agentType": "TARGET",
  "agentTag": "courier-agent",
  "hostCredentials": {
    "connectionName": "HTTP Target"
  },
  "customHostCredentials": {},
  "courier": {
    "collections": [
      {
        "name": "demo-api",
        "baseUrl": "https://api.example.com",
        "auth": { "type": "Bearer", "token": "s3cr3t" },
        "endpoints": [
          {
            "name": "customers",
            "httpVerb": "POST",
            "pathTemplate": "/customers/{id}",
            "bodyType": "JSON",
            "headers": [
              { "name": "X-Operation", "valueTemplate": "{__operation}" }
            ],
            "bindings": [
              { "name": "id", "location": "PATH", "type": "NUMBER" },
              { "name": "name", "location": "BODY" },
              { "name": "email", "location": "BODY", "required": false },
              { "name": "tenant", "location": "HEADER", "defaultValue": "acme" }
            ]
          }
        ]
      }
    ]
  }
}
```

With the table configuration:

```yaml
public:
  target: demo-api          # the Courier collection
  tables:
    whitelist:
      - customers           # the Courier endpoint (same name as the source table, or use `name:`)
    custom:
      customers:
        keys:
          - id
        columns:            # source column -> binding
          - id: id
          - full_name: name
          - email: email
```

#### What the bootstrapper does

1. Before configuring the agent, it creates the collections and endpoints of the `courier` block through `POST /api-agent/collections` and `POST /api-agent/endpoints`. Definitions that already exist (matched by name) are updated in place with `PUT`, so re-running the bootstrapper is idempotent. The `courier` block is validated first with the same rules CoreHub applies (`baseUrl` must be `http(s)://` without `user:pass@`, binding names unique and placeholder-safe, every `{placeholder}` of the path backed by a binding, BODY bindings only with a verb and body type that send a body, header names valid and none of the headers the HTTP client sets itself: `Host`, `Content-Length`, `Transfer-Encoding`, `Connection`).
   The header values of an endpoint are sent only to the origin (scheme, host and port) of the base URL they were entered for. CoreHub refuses (400) to move a collection's `baseUrl` to another origin while its endpoints hold header values entered for the stored one; with `"force": true` in the `courier` block the bootstrapper moves it anyway (`?force=true`) and enters every header value again with its endpoint.
2. It fills `customHostCredentials.outboundCollection` with the collection name when exactly one collection is configured and the property is not set.
3. It infers the target category as **NoSQL** for this agent even when `agents.json` has no entry for it (the catalog is regenerated by CI from the backoffice): no `CREATE TABLE` is attempted and target entities are created as `NoSqlEntity`. `TARGET_TYPE=NoSQL` and `CREATE_TABLE_IF_NOT_EXISTS=false` remain the recommended explicit settings in kits.

#### Courier block reference

- `collections[]`:
  - `name` (required): the collection name, used as the target **schema** of the pipeline.
  - `baseUrl` (required): `http://` or `https://` URL every endpoint path is appended to.
  - `auth` (optional, defaults to `{"type": "None"}`): `{"type": "Basic", "username", "password"}`, `{"type": "Bearer", "token"}` or `{"type": "ApiKey", "location": "HEADER"|"QUERY", "name", "value"}`. Secrets are encrypted at rest by CoreHub and never returned by its API, and are sent to the origin of `baseUrl` only.
  - `description`, `tags` (optional).
  - `endpoints[]`:
    - `name` (required): the endpoint name, used as the target **table** of the pipeline.
    - `httpVerb` (defaults to `POST`; alias `method`): `GET`, `POST`, `PUT`, `PATCH`, `DELETE`, `HEAD`, `OPTIONS`. One verb per endpoint for every operation; the operation itself travels in the body field `operationField` and in the `{__operation}` placeholder.
    - `pathTemplate` (alias `path`): path appended to the base URL, with `{binding}` placeholders for PATH bindings.
    - `bodyType` (defaults to `JSON` for `POST`/`PUT`/`PATCH`, `NONE` otherwise): `NONE`, `JSON` or `FORM_URLENCODED`.
    - `operationField` (defaults to `operation`): name of the body field carrying `Insert`, `Update` or `Delete`.
    - `headers[]`: `{"name", "valueTemplate"}`; the template may reference `{binding}` names and `{__operation}`.
    - `bindings[]`: `{"name", "location": "PATH"|"QUERY"|"HEADER"|"BODY" (defaults to BODY), "type": "STRING"|"NUMBER"|"BOOLEAN" (defaults to STRING), "required": true|false (defaults to true), "defaultValue", "description"}`. Every binding becomes a target column: PATH bindings fill the path, QUERY bindings become query parameters, BODY bindings become body fields, HEADER bindings are values for header templates. A binding that no source column is mapped onto takes its `defaultValue`.

- `force` (defaults to `false`): moves a collection to another origin although its endpoints hold header values entered for the stored one (see above).

The primary key of the endpoint, as discovered by the pipeline, is the first required PATH binding; without one a synthetic `_row` column is exposed.

### HTTP Source agent (Courier inbound)

The same agent (`agentTag: "courier-agent"`) also runs as a **source**: the **HTTP Source**. Since Core Hub 2.3.2.2 an inbound **route** is defined free of any pipeline (verb, path, bindings) in a **collection**, and the collection is attached to exactly one HTTP Source, the one whose `customHostCredentials.inboundCollection` names it. Core Hub serves every route on its own inbound server (`GLUESYNC_COURIER_PORT`, 8090 by default) under `/api-inbound/<basePath><path>`, and the pipeline of the HTTP Source decides what each route does:

- a **write** (`POST` = CREATE, `PUT` = UPDATE, `PATCH` = partial UPDATE, `DELETE`) becomes one row of every entity built on it, queued on disk and answered `202 Accepted`; the pipeline then delivers it to its target;
- a **read** (`GET`: READ when the path has a placeholder, LIST otherwise) answers from the target table of the one entity built on it, each `responseFields` entry under its own name;
- an **EXECUTE** calls the stored procedure or function that is the target of the one entity built on it (see *Stored procedures* below).

Every route is a table of the HTTP Source (schema = collection, table = route, columns = a write's bindings, a read's filters and response fields), so the usual YAML table configuration maps writes and reads onto target tables. The bootstrapper creates the collections and routes from the `courier` block of the SOURCE agent entry, and the **Personal API Tokens** clients call them with. The listener settings of Core Hub 2.3.2.1 and older (`inboundPort`, `inboundAllowPlainHttp`, `inboundTls*`, `serverThreads`, …) are no longer read: the bootstrapper drops them, with a warning.

#### Configuration example

```json
{
  "agentType": "SOURCE",
  "agentTag": "courier-agent",
  "hostCredentials": { "connectionName": "HTTP Source" },
  "customHostCredentials": { "inboundCollection": "shop", "maxBodyKb": 64 },
  "courier": {
    "collections": [
      {
        "name": "shop",
        "basePath": "shop",
        "allowlist": true,
        "endpoints": [
          {
            "name": "orders",
            "httpVerb": "POST",
            "path": "/orders/{id}",
            "operationBinding": "op",
            "bindings": [
              { "name": "id", "location": "PATH", "type": "NUMBER" },
              { "name": "op", "location": "QUERY", "required": false, "defaultValue": "Insert" },
              { "name": "status", "location": "BODY", "required": false },
              { "name": "amount", "location": "BODY", "type": "NUMBER", "required": false },
              { "name": "customer.city", "location": "BODY", "required": false }
            ]
          },
          {
            "name": "order",
            "httpVerb": "GET",
            "path": "/orders/{id}",
            "bindings": [{ "name": "id", "location": "PATH", "type": "NUMBER" }],
            "responseFields": [{ "name": "id", "type": "NUMBER" }, "status", { "name": "amount", "type": "NUMBER" }]
          },
          {
            "name": "place_order",
            "httpVerb": "POST",
            "path": "/place-order",
            "bindings": [{ "name": "customer" }, { "name": "amount", "type": "NUMBER" }],
            "routine": { "timeoutSeconds": 30, "answer": { "body": "ALL", "format": "JSON" } },
            "call": { "schema": "shop", "name": "place_order", "kind": "PROCEDURE" }
          }
        ]
      }
    ],
    "tokens": [
      { "name": "shop-client", "expiresInDays": 30, "outputFile": "/opt/secrets/http-source-token.json" }
    ]
  }
}
```

With the table configuration (source schema = collection, source table = route, source column = binding or response field):

```yaml
shop:
  target: public
  tables:
    whitelist:
      - orders
      - order
    custom:
      orders:
        keys:
          - id
        columns:
          - id: id
          - status: status
          - amount: amount
          - customer.city: city   # nested body field
          # `op` only chooses the operation: leave it unmapped
      order:                      # the read: its filters and response fields onto the columns they answer from
        name: orders
        keys:
          - id
        columns:
          - id: id
          - status: status
          - amount: amount
```

Clients then call `http://<corehub-host>:8090/api-inbound/shop/orders/42?op=Update` (or `GET .../orders/42`, `POST .../place-order`) with `Authorization: Bearer <token>`.

#### What the bootstrapper does

1. After adding the agent to the pipeline and before configuring it, it creates the **tokens** of `courier.tokens` (`POST /api-tokens`, permission scope `gluesync.https_agent`, scoped to this pipeline and this agent, and to the collections the token is for, so that it calls no other inbound collection). Active tokens with the same name are revoked first, so each run rotates them. The plaintext is written **only** to `outputFile` (JSON `{"token", "tokenId", "name", "pipelineId", "agentId"}`, owner-only permissions), never to the log: CoreHub shows it only once.
2. It creates or updates the **collections** (`/api-agent/inbound/collections`) and their **routes** (`/api-agent/inbound/endpoints`), matched by name; a route names no pipeline or agent. A collection with `"allowlist": true` admits only the tokens listed in its `allowedTokenIds` plus the tokens of this run that name it; `blockedTokenIds` are never admitted. CoreHub saves a collection only while an active token with the `gluesync.https_agent` scope, admitted by its lists, can call it: the tokens of this run are created first for that reason, and a collection with no token in `courier.tokens` is saved only if such a token already exists (otherwise the bootstrapper stops and says so). A create whose id CoreHub already stores (409, a definition renamed in the UI) is repeated as an update.
3. It sets `customHostCredentials.inboundCollection` to the collection the HTTP Source serves: the one the configuration names, else the only collection of the block. A block with several collections must name one; the others are created attached to nothing (their routes answer 404). Core Hub attaches a collection to one HTTP Source only: when the HTTP Source of another pipeline holds it (a run that failed earlier leaves its pipeline behind), the bootstrapper stops before writing anything, and the restore does the same.
4. Source entities are created as `NoSqlEntity` (the agent is object-store-like, see `EMBEDDED_AGENT_CATEGORIES`); `SOURCE_TYPE=NoSQL` remains the recommended explicit setting in kits.
5. Once the entities of the tables list exist, and before the pipeline starts, it creates the entity of every EXECUTE route with a `call` (`courier_routine_entities.py`).

The `courier` block is validated first with the rules CoreHub applies to routes, so a wrong configuration fails before anything is sent.

#### Stored procedures (EXECUTE routes)

An EXECUTE route is the API's contract: its bindings (a JSON body, top-level keys only; PATH, QUERY and HEADER bindings too) and `routine`, the options of the call and its return type. The entity built on it is the implementation: its target is the routine, each IN or INOUT parameter takes the binding mapped onto it (none: NULL), and one output of the routine is mapped onto the route's `_response` column and returned as it is (no field function, no mapping function). Discovery lists no routine, so the bootstrapper builds that entity from the route's `call`, not from the tables list: it reads the routine on the pipeline's target agent (`GET /api-agent/inbound/routines/target`), the route's table from the HTTP Source's discovery, and saves the entity (`PUT /pipelines/<id>/config/entities`; an entity of the tables list with the same name is replaced, so give it another one). Core Hub checks the call when it saves it: a binding onto an OUT parameter, or an output that does not give the route's return type, is refused.

- `routine`: `{"readOnly" (false; GET is then allowed too and the call is rolled back), "timeoutSeconds" (30, 1 to 3600), "ownTransaction" (false; autocommit for a routine that commits by itself), "answer": {"body": "ALL"|"ROWS"|"VALUE"|"OUTPUT" (ALL), "format": "JSON"|"XML" (JSON)}}`. A route with `routine` or `call` is an EXECUTE (`POST` only, `GET` too when read-only); a form body is refused.
- `call`: `{"schema" (required; on MySQL and MariaDB the database), "name" (required), "kind": "PROCEDURE"|"FUNCTION" (read from the catalog when left out), "parameters": {"<parameter>": "<binding>"|null} (by default each parameter takes the binding of its name, ignoring case and a `p_` prefix), "response": "_result"|"_rows"|"_value"|"_return"|"<OUT parameter>" (by default the one the return type names: `_result` for ALL, `_rows` for ROWS, `_value` for VALUE, `_return` or the only OUT parameter for OUTPUT), "entityName" (the route's name)}`. Only a route of the collection the HTTP Source serves can have one.

#### Courier inbound block reference

- `collections[]`:
  - `name` (required): the collection name, used as the source **schema** of the pipeline.
  - `basePath` (defaults to the name): the first URL segment, `/api-inbound/<basePath>/...`; one segment of letters, digits, `.`, `_`, `~`, `-` (no `/`), unique across collections.
  - `allowlist` (defaults to `false`), `allowedTokenIds` (token ids admitted on top of the tokens of this run), `blockedTokenIds` (token ids never admitted; a token cannot be on both lists), `description`, `tags`.
  - `endpoints[]` (the routes):
    - `name` (required): the route name, used as the source **table** of the pipeline.
    - `httpVerb` (alias `method`, defaults to `POST`): `POST`, `PUT`, `PATCH`, `DELETE` or `GET`.
    - `operation` (defaults from the verb): `CREATE` (POST), `UPDATE` (PUT, PATCH), `DELETE` (DELETE), `READ` (GET with a path placeholder), `LIST` (GET without), `EXECUTE` (a route with `routine` or `call`). Two routes of a collection cannot share a verb and a path shape.
    - `path` (alias `pathTemplate`, defaults to `/`): each `{placeholder}` is a whole segment and has a required PATH binding with the same name. A READ needs one, a LIST takes none.
    - `bodyType` (defaults to `JSON` for POST/PUT/PATCH, `NONE` otherwise): `JSON`, `FORM_URLENCODED` (alias `FORM`) or `NONE`.
    - `bindings[]`: `{"name", "location": "PATH"|"QUERY"|"HEADER"|"BODY" (defaults to BODY), "type": "STRING"|"NUMBER"|"BOOLEAN" (defaults to STRING), "required" (defaults to true), "defaultValue", "description"}`. Every binding becomes a source column. A dotted BODY name (`customer.city`) reads a nested field; an object or array arrives as raw JSON text. Names are unique ignoring case, `_seq` and `_response` are reserved, `Authorization`, `Proxy-Authorization` and `Cookie` cannot be bound, BODY bindings need POST, PUT or PATCH. A read takes PATH and QUERY bindings only (its filters; a READ PATH only). A `defaultValue` must fit its binding: a STRING at most 255 characters and a NUMBER a NUMERIC(18,2) on a write or a read, a number of at most 38 digits on either side of the point on an EXECUTE.
    - `responseFields[]` (reads only, at least one): `{"name", "type" (STRING)}` or a bare name; a filter and a response field of the same name are one column, spelled and typed alike.
    - `keyBindings`: the bindings forming the row key (each required). Defaults to the required PATH bindings; without any, the synthetic `_seq` column (the request sequence) is the key of a write, so every request is a new row. `UPDATE`, `DELETE` and an operation binding need a real key, and so does a read (a filter or response field: it also orders a LIST).
    - `operationBinding`: a STRING binding whose value (`Insert`, `Update`, `Delete`, any case) overrides the operation of the write; a PATCH takes none.
    - `maxRows` (defaults to 200, 1 to 10000): the rows a LIST answers at most.
    - `routine`, `call`: see *Stored procedures*.
- `tokens[]`: `{"name" (required), "outputFile" (required), "expiresInDays", "collections" (defaults to every collection of the block)}`. A token joins the allowlist of its `collections` and is scoped to them (`collectionScopes`, CoreHub 2.3.2.1 with gluesync-kotlin !2954): it is refused on every other collection.

**Export.** `python courier_export.py --pipeline <id> [--include-secrets]` prints the `courier` block of every HTTP agent of a pipeline, in this same shape and with the ids of the stored definitions, ready for `config.json`; for an HTTP Source, the collection it is attached to (`customHostCredentials.inboundCollection`) with all its routes (without `call`: the routine an EXECUTE route calls is its entity's, exported with the other entities). The Gluesync Automator's backup carries the same block in `agents-config.yaml`, and its restore provisions it before configuring the agent. Personal API Tokens aren't exported: restoring one would revoke the token the clients use. A restore onto another Core Hub needs a `tokens` entry, or a token created there first. The auth secret of an outbound collection is never returned by Core Hub: a restore onto the Core Hub that stores the collection keeps it, onto another one it has to be written into the block. Outbound header values are masked unless `--include-secrets` (SUPER_ADMIN). A masked value sent back keeps the stored one only on the Core Hub that stores the endpoint, while the collection stays on the same origin; anywhere else the block is refused before anything is written, naming each header whose value has to be typed in. A collection is served by one HTTP Source: the Automator's restore refuses, before writing anything, to attach a collection that the HTTP Source of a pipeline that still exists holds (a copy next to the original needs its collection renamed, name and `basePath`, as the Automator round trip does). The HTTP Source provisioning needs Core Hub 2.3.2.2 or later. If the Courier export of an agent fails, the Automator's backup logs a warning and goes on without its `courier` block.
- `force` (defaults to `false`): CoreHub refuses (409) to change a route in a way that breaks an entity built on it; `true` changes it anyway, and those entities break. It never takes a collection away from the HTTP Source that holds it.

The entity of an endpoint that only deletes (a `DELETE` endpoint binding just its key) must map only the key columns: the relational targets refuse a row that does not cover every target column of the entity. An endpoint that writes all three operations through an operation binding does not have the problem.

## Getting Started

1. Clone the repository:
```bash
git clone https://gitlab.com/molo17-public/gluesync/gluesync-bootstrapper.git
```

2. Install the required Python packages:
```bash
pip3 install -r requirements.txt --break-system-packages
```

3. Configure your schema in `table-list-template.yaml`
4. Set up your agent configuration in `config.json` (if you want bootstrapper to configure also agents' connection properties)
5. Start the synchronization process

### Before you start

The tool is interactive, that means that it requires you to have a Gluesync deployed and running since it directly talks to the CoreHub API to retrieve all the needed informations from source and target databases involved in the pipeline setup you're configuring.

### Getting a valid authentication token

In order to use the tool you need to get a valid authentication token from the CoreHub API. You can get a valid token in at least 3 ways:

1. By logging in to the CoreHub Web UI and copying the token from the browser's cookies;
2. By looking for the token within the main.py script execution logs if you're automating the process end-to-end;
3. By using an http client like Postman or curl to call the CoreHub API and get a valid token.

In the following example we will show you how to get a valid token using curl:

```bash
curl -X POST https://<corehub-url>/authentication/login -H "Content-Type: application/json" -d '{"username":"<username>","password":"<password>"}'
```

Default username and password are `admin` and `admin`. Keep in mind that at the first login you will be prompted to set a new password, you will need to use that new password to get a valid token.

### Usage of main.py

The `main.py` script is the main entry point for the Gluesync Bootstrapper. It is used to start the synchronization process, creating a new pipeline and starting the agents based on the given config.json file. That config file should contain the connection properties for the source and target databases.

To run the script, use the following command:

```bash
python main.py --config <path_to_config> --token <auth_token> [--pipeline-name NAME] [--skip-errors] [--chunk-size <number>]
```

- `--pipeline-name`: Optional name for the pipeline. If not provided, a random name will be generated.

Alternatively, you can configure the script using environment variables:

```bash
# Set environment variables
export FILE_CONF_PATH="./my-config.json"
export CORE_HUB_URL="https://my-corehub:1717"
export DEFAULT_PASSWORD="my-secure-password"
export SOURCE_TYPE="mssql"
export TARGET_TYPE="couchbase"

# Run the script
python main.py
```

Available environment variables:

- `FILE_CONF_PATH`: Path to the configuration file (default: `./config.json`)
- `CORE_HUB_URL`: URL of the CoreHub service (default: `https://localhost:1717`)
- `DEFAULT_PASSWORD`: Password for authentication (default: `admin`)
- `ADMIN_PASSWORD`: Optional. The admin password to set when Core Hub requires the change at the first login (at least 12 characters with a lowercase letter, an uppercase letter, a digit and a symbol, different from `DEFAULT_PASSWORD`); a random one when unset. A password that is not acceptable, or that Core Hub refuses, fails the run with a message that does not include it
- `SOURCE_TYPE`: Source agent type (default: `RDBMS`)
- `TARGET_TYPE`: Target agent type (default: `NoSQL`)
- `START_SYNC`: Set to `false` to configure the pipeline and leave every entity stopped (default: `true`)
- `BOOTSTRAPPER_RESULT_FILE`: Where the run writes `{"pipelineId", "pipelineName", "status"}` (`complete` or `failure`) when it ends (default: `bootstrapper-result.json` next to `main.py`, `/opt/python/bootstrapper-result.json` in the image; empty turns it off)

**Admin credentials**: When Core Hub asks for the default password to be changed at the first login, the bootstrapper sets `ADMIN_PASSWORD` when it is set, else a random one, and stores it in `/opt/config/admin_credentials.json` (`{"username": "admin", "password": ...}`, written atomically, permissions `0600`), next to the login token in `/opt/config/auth_token.json`. The token expires after minutes and does not survive a Core Hub restart; the password does. A re-run in the same container and the Automator round trip log in with the saved password first, then with `ADMIN_PASSWORD`, then with `DEFAULT_PASSWORD` (a password is never tried twice), so `ADMIN_PASSWORD` also works when no credentials file exists yet. The password is never logged.

**Note**: Source and target schema information is now automatically read from the `table-list-template.yaml` file in the `schemas` section, eliminating the need for `CREATE_ENTITIES_FROM_SCHEMA` and `TARGET_SCHEMA` environment variables.

### Windows container image

The demo-kits that run on the Windows runners use a Windows container image of the bootstrapper to do what the Linux image does in the Linux kits: complete the first access of a fresh Core Hub (`hub-first-login`) and create the pipeline. It is `Dockerfile.windows`: `gluesync-bootstrapper.exe` (PyInstaller one-file, built on Server Core with Python 3.13) copied into a Nano Server `pwsh` image, so there is no Python in the container.

```
nexus.hq.molo17.com/molo17-local/gluesync-bootstrapper:<version>-win-nanoserver-ltsc2022     (also ltsc2019)
nexus.hq.molo17.com/molo17-local/gluesync-bootstrapper:<branch-slug>-win-nanoserver-ltsc2022 (branch and merge request builds)
```

`<version>` is derived like the Linux image's: the part of the `tag-*` / `beta-*` tag that starts at the first `N.N.N` (`tag-v2.8.13` gives `2.8.13`). A GA tag (`tag-vX.Y.Z`) also moves `latest-win-nanoserver-<ltsc>`; alpha and beta tags do not. Release tags are copied to Docker Hub (`molo17/gluesync-bootstrapper`) too, as the Linux image is. A branch or merge request pipeline that changes the image's inputs (`*.py`, `utils/`, `agents.json`, `Dockerfile.windows`, the spec, the requirements, the smoke scripts, `.gitlab-ci.yml`) builds and pushes the branch tag on its own, so a Windows kit can use the image before the merge; `bootstrapper_windows_smoke_*` then pulls the pushed tag and runs `scripts/windows-image-smoke.ps1` on the Windows runner.

**Entrypoints** (`ENTRYPOINT ["C:\opt\python\gluesync-bootstrapper.exe"]`, so `command:` takes the arguments):

| Linux image | Windows image |
|---|---|
| `CMD python main.py` (the bootstrapper) | no argument, or `run`, `--pipeline-name NAME` |
| `entrypoint: ["python", "-c"]` with the inline first-login script | `command: ["hub-first-login"]`, or `entrypoint: ["C:\\opt\\python\\gluesync-bootstrapper.exe", "hub-first-login"]` |
| `python3 create_all_entities.py ...` (started by `main.py` once per schema) | the exe starts itself as `create-entities ...`, nothing to configure |
| - | `self-test` (loads every bundled module, no Core Hub), `--version`, `--help` |

`hub-first-login` is the Linux script: `POST /authentication/login` as admin/admin until Core Hub answers, `POST /authentication/reset-password` to `HUB_ADMIN_PASSWORD` when it asks for the change (`DEFAULT_PASSWORD` is used when `HUB_ADMIN_PASSWORD` is not set), `admin password already set` when the new password already logs in. It waits `HUB_LOGIN_ATTEMPTS` (90) times `HUB_LOGIN_INTERVAL` (2 seconds), or `--attempts` / `--interval`. Exit codes: `0` done, `1` Core Hub answered something unexpected, `2` Core Hub never answered (`ERROR: Core Hub not reachable at <url> after N attempt(s)`, no traceback).

**Environment**: the same variables with the same defaults as the Linux image (`CORE_HUB_URL`, `FILE_CONF_PATH`, `TABLE_LIST_YAML`, `SOURCE_TYPE`, `TARGET_TYPE`, `DEFAULT_PASSWORD`, `ADMIN_PASSWORD`, `CREATE_TABLE_IF_NOT_EXISTS`, `ENTITY_START_TIMEOUT`, `START_SYNC`, `SSL_ENABLED`, `SSL_SKIP_VERIFY`, `LOG_LEVEL`, `LOG_DIR`, `UDF_PATH`, `TEST_NAME`, `JOB_ID`, `VERSION`, `BOOTSTRAPPER_RESULT_FILE`, ...), plus `HUB_ADMIN_PASSWORD`, `HUB_LOGIN_ATTEMPTS` and `HUB_LOGIN_INTERVAL` for `hub-first-login`.

**Paths**: the Linux path behind a drive letter. `/opt/config` is `C:\opt\config` (the code still says `/opt/config`; Python on Windows resolves it to `C:\opt\config`).

| Linux image | Windows image | Used for |
|---|---|---|
| `/opt/python` | `C:\opt\python` | the exe; `bootstrapper-result.json` (`docker cp` it out like on Linux) |
| `/opt/config` | `C:\opt\config` | `auth_token.json`, `admin_credentials.json`; default `FILE_CONF_PATH` and `TABLE_LIST_YAML` folder |
| `/opt/custom-folder`, any folder a kit mounts | any folder, e.g. `C:\opt\custom-folder` | `config.json`, the table list |
| `/logs` | `C:\logs` | `LOG_DIR` |
| `/opt/udfs` | `C:\opt\udfs` | `UDF_PATH` |

Differences to keep in mind when porting a Linux kit:

- **Mount folders, not files.** A Windows container cannot bind-mount a single file (the Linux kit's `./config.json:/opt/custom-folder/config.json`). Mount the folder that holds the file; do not mount over a folder that has content in the image (`C:\opt\config` is empty on purpose, `C:\opt\python` is not a mount target).
- The base is Nano Server: no `python`, no `cmd`; `pwsh` is there (`--entrypoint pwsh`) for a health check script. `platform: linux/amd64` goes away, and `ltsc2022` images run on `ltsc2022` hosts (process isolation), `ltsc2019` on `ltsc2019`.
- `USE_SDK=true` is not supported (the SDK submodule is not in the image) and the logs are not forwarded to Logstash: that handler is only enabled when `/.dockerenv` exists, which a Windows container has not. The container's stdout is the log.
- `--help` lists the exe's commands; `main.py` itself only parses `--pipeline-name`.

Example (the two services of a kit, on a Windows host):

```yaml
services:
  hub-first-login:
    image: nexus.hq.molo17.com/molo17-local/gluesync-bootstrapper:${GSBOOTSTRAPPERVERSION}-win-nanoserver-ltsc2022
    environment:
      - CORE_HUB_URL=http://gluesync-core-hub:1717
      - HUB_ADMIN_PASSWORD=Test123!
    command: ["hub-first-login"]
    depends_on:
      gluesync-core-hub:
        condition: service_started

  gluesync-bootstrapper:
    image: nexus.hq.molo17.com/molo17-local/gluesync-bootstrapper:${GSBOOTSTRAPPERVERSION}-win-nanoserver-ltsc2022
    environment:
      - TEST_NAME=my-kit
      - FILE_CONF_PATH=C:\opt\custom-folder\config.json
      - TABLE_LIST_YAML=C:\opt\tables\tables-list.yaml
      - CORE_HUB_URL=http://gluesync-core-hub:1717
      - DEFAULT_PASSWORD=Test123!
      - TARGET_TYPE=SQL
      - CREATE_TABLE_IF_NOT_EXISTS=false
      - JOB_ID=${JOB_ID}
    volumes:
      - { type: bind, source: ./config, target: 'C:\opt\custom-folder' }   # config.json
      - { type: bind, source: ./kit-auth, target: 'C:\opt\config' }          # auth_token.json, admin_credentials.json
      - { type: bind, source: ./tables, target: 'C:\opt\tables' }            # tables-list.yaml
    depends_on:
      hub-first-login:
        condition: service_completed_successfully
```

To build it by hand on a Windows host: `docker build -f Dockerfile.windows --build-arg WINDOWS_TAG=ltsc2022 --build-arg VERSION=dev -t gluesync-bootstrapper:win .` (the base images come from Nexus). The `pwsh` base is `7.6.2` for now; a separate MR moves the pwsh base images to `7.6.7`, bump it in `Dockerfile.windows` when that lands. `requirements-bootstrapper.txt` is the dependency list of the exe (the Automator and MCP packages of `requirements.txt` are not needed); `integration-tests/test_bootstrapper_windows_image.py` fails when `main.py` imports something it does not list.

### Export round trip (`automator_roundtrip.py`)

`automator_roundtrip.py` checks that a live pipeline survives an Automator export and restore:

1. it exports the pipeline to a table-list YAML, the same export as `export_template_from_corehub.py`;
2. it restores that YAML as a second pipeline named `<name> [automator round-trip]`, through `main.py` with `START_SYNC=false` and `CREATE_TABLE_IF_NOT_EXISTS=false`, using the agent config in `FILE_CONF_PATH`;
3. it exports the restored pipeline;
4. it checks that the entities, groups and Chronos schedules of both pipelines match (ids are compared by name, runtime state is ignored) and that both exports are identical.

```bash
python automator_roundtrip.py --pipeline <PIPELINE_ID> --output-dir ./roundtrip
```

The output directory holds both exports, both CoreHub snapshots, `restore.log`, `report.json`, a `.diff` per failed check and `junit.xml`. The exit code is 0 when every check passes. It authenticates with a Gluesync SDK token when `USE_SDK` is on (keeping that session open, since Chronos only accepts the token while it is), else by logging in as `admin` with the password the bootstrapper saved when it changed the default one (`admin_credentials.json`, next to `--token-file`), else by logging in with `ADMIN_PASSWORD`, else with `DEFAULT_PASSWORD`, else with the token saved in `--token-file` (default `/opt/config/auth_token.json`). Chronos is read at CoreHub's `/chronos` path, then at `CHRONOS_URL`; when the template in `TABLE_LIST_YAML` declares schedules, a Chronos that cannot be read fails the check.

A pipeline with an HTTP Source is round-tripped on Core Hub 2.3.2.2+: a collection belongs to one HTTP Source, so the copy is restored with the collection's name and `basePath` suffixed with `-roundtrip` (also in the restored YAML, as `restore-export.yaml`), under a Personal API Token of its own whose plaintext is written to a temporary folder outside `--output-dir` and removed afterwards. The restored side is mapped back to the original names, and the `courier` check ignores ids and token ids.

The gluesync-demo-kits integration tests run it for every bootstrapper service of a kit once the kit's own tests are green, and a failed round trip fails the kit.
### AI Studio settings backup (`ai_settings.py`)

On Gluesync 2.3.0.1 and later, Core Hub exports every AI setting as one bundle: LLM providers, AI Studio agents, model deployments, skill and agent versions, skill attachments, remote MCP servers, Enterprise Brain settings, platform API keys, budgets and each user's conversation retention. Conversations, memories, runs and the Enterprise Brain index are not part of it. Ids and versions are kept, so a restore on another Core Hub keeps every reference between settings.

Secrets (provider API keys, remote MCP credentials, API key hashes) are included only on request, sealed with a passphrase of at least 12 characters; the same passphrase is needed to restore them. Core Hub hands them out only to a signed-in user who gives their current password again, and never to a personal API token. Without secrets, the restore lists what is left to redo (a provider key to enter again, an MCP sign-in, an API key to issue again).

```bash
export CORE_HUB_URL=https://my-corehub:1717
export AI_SETTINGS_PASSPHRASE='a long passphrase you keep'
export AI_SETTINGS_CURRENT_PASSWORD='your Core Hub password'
python ai_settings.py export --output ai-settings.json --include-secrets
python ai_settings.py import --input ai-settings.json --dry-run
python ai_settings.py import --input ai-settings.json
python ai_settings.py compare before.json after.json
```

The passphrase is read from `AI_SETTINGS_PASSPHRASE` (or the variable `--passphrase-env` names), never from the command line. The token comes from `--token`, `AI_SETTINGS_TOKEN`, or a login as `admin` with `DEFAULT_PASSWORD`; it must be a sign-in token, not a personal API token, to export secrets. Exporting secrets also needs the signed-in user's current password, read from `AI_SETTINGS_CURRENT_PASSWORD` (or the variable `--password-env` names); when the script signs in as `admin` itself, `DEFAULT_PASSWORD` is used. In the Automator, the Backup tab exports the AI settings, asking for your Core Hub password when secrets are included, and the Import tab restores them (Check runs a dry run). The full Core Hub backup adds them as `ai-settings.json`.

#### Not included in the full backup

Core Hub's backup settings (Settings → Backup: the `/backup` routes and the `BACKUP_CONFIGURATION` key) and its recovery key are intentionally neither exported nor imported by the full export, Import All or the Automator. The recovery key is a secret held by a person, and the stored public key would be useless, or worse misleading, on a restored installation. Restore Core Hub's own backups with its offline command (`--restore-backup`, `--reset-connect`), then enable backups again in Settings → Backup.

### GS1 configuration import (`gs1_import.py`)

Moves the entities of a GS1 (Gluesync 1.x) configuration onto a Gluesync 2 pipeline. The converter (`gs1_migration`) turns sql-to-nosql Query and QueryDataModeling entities into Query entities and nosql-to-sql DataModeling entities into document models, and reports what became of every GS1 entity (bucket `FLAT`, `MULTI_LEVEL`, `DOCUMENT_SPLIT` or `UNSUPPORTED`, with the reasons). Secret-looking keys (`password`, `token`, `certificate`...) are removed before the file is read and listed by path. Core Hub then checks every draft: a Query draft is described against the source agent (Core Hub refuses a statement that depends on the moment it runs or a key that is not a plain column, and proposes the keys GS1 took from the FROM table), and every draft is validated as an entity. Nothing is saved until you confirm.

```bash
export CORE_HUB_URL=https://my-corehub:1717
export GS1_IMPORT_TOKEN=...            # else a login as admin with DEFAULT_PASSWORD
python gs1_import.py convert --config gs1-config.json --pipeline <PIPELINE_ID> --output gs1-report.json
python gs1_import.py import --config gs1-config.json --pipeline <PIPELINE_ID> --entities ORDERS,LINES
```

`--repository` names the GS1 product (`SQL_TO_NOSQL`, the default, `NOSQL_TO_SQL` or `NOSQL_TO_SQL_SYBASE`), `--source-agent` and `--target-agent` default to the pipeline's agents, and `--root-counts counts.json` (`{"ORDERS": 54321}`) sets each draft's delete window to 1 % of its roots, at least 100. `convert --offline` converts without calling Core Hub, so no structure check runs. `import` asks before saving; `--yes` confirms on the command line. In the Automator, the Import tab has the same flow: pick the file, the pipeline and the GS1 product, *Convert and check*, tick the drafts in the report, then *Save chosen entities* and confirm. See [docs/gs1-import.md](docs/gs1-import.md) for what the converter does with each GS1 setting and the cut-over that follows.

### Custom backup import (Automator and `import_backup --plan`)

Import All still imports everything in a backup ZIP. To import only part of it, or to change it on the way in, use **Customize…** next to Import All in the Automator:

1. **Analyze**: pick the backup ZIP and click *Customize…*. The Automator lists each pipeline with its entities, agents and parts. Core Hub is not touched.
2. **Customize**: per pipeline you can untick it, rename it, resume into an existing pipeline (`resumeInto`), choose what happens to entities and pipeline names that already exist, untick or rename entities (target schema, target table, entity name), change agent host, port, database, username and password, and skip parts (UDFs, function collection, schedules, groups, table creation). You can also skip the global parts (notifications, users, access policies).
3. **Preview**: shows what would be created, renamed, resumed or refused. It only reads from Core Hub (`GET`) and changes nothing.
4. **Import selected**: available after a clean preview, and disabled again by any later edit. *Download plan JSON* saves your choices.

Choices apply to that run only. An empty plan (`{}`) behaves exactly like Import All. The Automator runs one import at a time; a second import gets HTTP 409. An import, an analysis, a preview, a validation, a restore or an entity run keeps the session it started with, and so does every other request the Automator serves in a worker thread (the full Core Hub backup export `POST /api/export/full-backup`, which sends the secrets it reads to its Core Hub to be sealed, the AI settings export, which sends the current password, and the GS1 conversion and save): a login (to the same or another Core Hub) or a logout while it runs is the session of what comes after it, and never changes where the job's requests go, the token they carry, the secrets they send or the password the job re-logs in with after a 401. While analysis waits for Import selected, the backup is stored owner-only (mode 0600) and is deleted after the import or after an hour.

The same plan works from the command line through one shared module (`import_plan.py`, which documents the full schema):

```bash
# write the default (empty-choice) plan of a backup, offline
python -m automator_app.import_backup backup.zip --write-plan plan.json
# edit plan.json, then check it without writing anything, then import
python -m automator_app.import_backup backup.zip --plan plan.json --dry-run
python -m automator_app.import_backup backup.zip --plan plan.json
```

A plan never holds a password, and a plan with a password key is refused. In the Automator, new agent passwords travel separately with the request and are never stored. From the CLI, set `"passwordRef": "env:NAME"` in the agent's entry and export `NAME`. Passwords, including those read from `passwordRef` variables, `GS_IMPORT_AGENT_PASSWORD_*` and `passwordEnv`, are redacted from logs and are never written to the work directory or returned in responses.

Entities are named `SOURCESCHEMA.TABLE`, using the backup's own names. A name without `@@n` also matches its `@@n` variants. Unknown pipelines, tables or agents, a plan that selects nothing, and name clashes with `onExistingPipeline: "fail"` are all refused before anything is written.

### Customize entity creation (Automator Create / Bulk / `create_all_entities --plan`)

Create entities (`/api/run`), Bulk create (`/api/bulk/create`) and the CLI share one **entity Customize** plan: a single-pipeline subset of the backup Customize plan JSON (`import_plan.load_entity` / `apply_entity`). Use **Customize entity creation** on the Automator Create Entities page (or pass `--plan` / `--include` on the CLI).

What the plan can do:

- **include / exclude** tables (`SCHEMA.KEY`, `@@n` included). A bare `SCHEMA.TABLE` still expands to every `@@n` variant (unchanged). Include/exclude may also name an exact **entityName** when that name is unique in the YAML; ambiguous names must use `SCHEMA.KEY`.
- **Automator entity picker**: after upload + pipeline selection, the UI loads the entity list from the existing preview endpoint into a checkbox table (entityName, exact id, source→target, SQL/NoSQL type, already-exists). Select all/none, search filter, selected count, grouping by schema. MultiTable chains (same `chainId`) select/deselect together; a partial chain shows a warning. All checked omits `entities.include`; none checked blocks Start. Free-text include/exclude remain under **Advanced** and override the picker when filled.
- **overrides**: `targetSchema`, `targetTable`, `entityName` per table; `tableTargetSchema` map
- **remap**: schemas / tables / groups (applied through `ImportOptions`, same as backup)
- **onExistingEntity**: `skip` | `update` | `fail`
- **parts**: skip `udfs`, `groups`, `functionCollection`, `createTables`, `schedules`
- **dryRun**: plan the run without creating anything (Automator `dryRun`, CLI `--dry-run`)

What it refuses (use backup Customize instead): `agents`, `globals`, `resumeInto`, `name`, `import`, `onExistingPipeline`, and any password / secret key. At most one `pipelines` entry. An empty plan (`{}` / omit) keeps current behaviour exactly.

Preview uses `POST /api/entities/plan/preview` (also powers the picker inventory). *Download plan JSON* saves the **current selection** (picker or advanced). No new Core Hub APIs (works with Core Hub &lt;2.3).

```bash
# draft a plan offline from a YAML, then edit and apply
python create_all_entities.py --pipeline PIPE --yaml-file tables.yaml --write-plan plan.json
python create_all_entities.py --pipeline PIPE --source-schema S --target-schema T \
  --source-type SQL --target-type SQL --token "$TOKEN" --yaml-file tables.yaml --plan plan.json

# one-pipeline selection without a plan file (repeatable; merge into --plan when both are set)
python create_all_entities.py --pipeline PIPE --source-schema S --target-schema T \
  --source-type SQL --target-type SQL --token "$TOKEN" --yaml-file tables.yaml \
  --include SCH.TAB1 --include SCH.TAB2@@2 --exclude SCH.TAB3
```

Object-store / streaming / NoSQL targets still skip create-table (same as Import All). Core Hub &lt;2.3 needs no new APIs.

### Transactions Auditing

Backup, restore and import carry the **transactions audit configuration** of each pipeline (Gluesync 2.3.4.0 and later): the store (the target agent that holds the ledger), the level, the failure policy, the scope, the schema and the table layout. They never carry the ledger itself (its rows live in the store), nor the gaps, sessions and activity of the audit.

An export writes a `transactionsAudit` section into the pipeline YAML: inside the schema when the YAML has one schema, at the root when it has several (as the pipeline schedules). The section names things instead of pointing at ids, because ids change on a restore:

```yaml
transactionsAudit:
  state: RECORDING            # informational: what it was at backup time
  store:
    own: true                 # the target agent of this pipeline; or pipelineId/pipelineName of another one
    agentTag: mssql
  level: TRACE
  onStoreFailure: HOLD
  scope: {mode: SELECTED, entities: [orders, items]}   # entity names
  schema: GLUESYNC_AUDIT
  layout: SINGLE_TABLE
  tableName: TRANSACTIONS_LEDGER
```

A restore sets the configuration (`PUT /pipelines/{id}/transactions-audit`) once **every pipeline of the backup exists** (the store may be the target agent of another pipeline), and **never starts a recording**: a start creates tables in the store and needs its statements confirmed. Start it again from the Web UI, the API or a Chronos task; the ledger tables are appended to. What cannot be restored (the store pipeline or agent is missing, an entity of the scope is missing, Core Hub refuses, Core Hub older than 2.3.4.0) is a warning of the restore and leaves the audit unconfigured; the rest of the restore goes on. When the export itself could not read the audit, the YAML carries `transactionsAuditError` and the restore says so, instead of passing for "no audit".

The older shape of the key (`enabled`, `targetAgentId` as agent id or tag, `deepTrace`) is still read: it becomes a store on that target agent of the pipeline (or its only target agent), at Trace. `enabled: false` configures nothing.

The round-trip check (`automator_roundtrip.py`) compares the configuration of the original and of the restored pipeline (state and ids aside).

### Bidirectional Conflict Detection (2.3.4+)

Export, single-pipeline import, and full-backup restore preserve entity-level `conflictDetection` on the target `entityType` (Gluesync 2.3.4.0 and later) under `customProperties.target.conflictDetection`. Default `mode: NONE` is omitted on both export and import so Core Hub versions older than 2.3.4 remain unchanged.

```yaml
customProperties:
  target:
    insertConflictStrategy: SKIP
    conflictDetection:
      mode: BEFORE_IMAGE
      gluesyncOwnedColumns: [GS_SYNC_TS]   # optional
      granularity: COLUMN                  # optional (default ROW)
      columnGroups: [[ADDR, ZIP, CITY]]    # optional (COLUMN mode)
      conflictRateThresholdPercent: 30     # optional (default 20)
```

Supported paths:
- **Automator multi-pipeline archive restore (recommended for bidirectional pairs)**: runs in **two phases** because Core Hub refuses to save an entity with active `conflictDetection` before its reverse pipeline exists (rule R8). Phase 1 creates all pipelines and entities with `conflictDetection` deferred, and Phase 2 applies `conflictDetection` via `PUT /pipelines/{pipelineId}/config/entities` once every pipeline exists — remapping explicit `reverseEntity` pipeline and entity IDs (including `Remap` entity prefix/suffix) and respecting `onExistingEntity: skip`. If only one half of a pair is imported or Core Hub rejects the policy, a clear warning is recorded without aborting the rest of the restore.
- **Single-pipeline / CLI import (`main.py`, `create_all_entities.py`)**: applies `conflictDetection` immediately on both `SingleTable` and `MultiTable` entities (requires the reverse pipeline to already exist on Core Hub for auto-inferred pairing). Any explicit `reverseEntity` IDs from an exported backup are stripped with a warning, since cross-pipeline ID remapping requires Automator multi-pipeline archive restore.

Parameters:

- `--config`: Required. Path to the agent configuration file
- `--token`: Required. Authentication token for API access
- `--skip-errors`: Optional, default is `true`. Continue execution even if errors occur
- `--chunk-size`: Optional. Number of entities to process in each chunk (default: 50)
- `--enable-scheduling`: Optional. Enable creation of schedules from YAML config

Note: The script will create a new pipeline and start the agents based on the given config.json file. It will also perform a chained call to `create_all_entities.py` to create all the entities in the CoreHub if a `table-list-template.yaml` is provided.

### Scheduling with Chronos

The Gluesync Bootstrapper now integrates with Chronos for automated scheduling of pipeline and entity operations. You can define schedules in the `table-list-template.yaml` file at two levels:

1. **Pipeline-level schedules**: Applied to the entire pipeline
2. **Entity-level schedules**: Applied to specific entities

#### Configuring Schedules

Schedules can be configured using either a cron expression or a user-friendly schedule definition:

```yaml
# Using cron expression
schedules:
  - name: "Daily snapshot"
    description: "Create snapshot daily at midnight"
    task_type: "entity_snapshot"  # entity_start, entity_stop, entity_snapshot
    cron_expression: "0 0 * * *"  # Every day at midnight
    enabled: true
    with_snapshot: false  # Optional, default is false

# Using user-friendly schedule
schedules:
  - name: "Weekend refresh"
    description: "Refresh data on weekends"
    task_type: "entity_start"  # entity_start, entity_stop, entity_snapshot
    schedule:
      days_of_week: ["saturday", "sunday"]
      hour: 2
      minute: 0
    with_snapshot: true  # Take snapshot before starting the entity
    enabled: true
```

#### Task Types

Supported task types for pipeline-level schedules:

- `pipeline_start`: Start the entire pipeline
- `pipeline_stop`: Stop the entire pipeline
- `pipeline_snapshot`: Create a snapshot of the entire pipeline
- `pipeline_redo`: Trigger redo (snapshot + CDC restart) for the entire pipeline
- `pipeline_enter_maintenance`: Enter maintenance mode for the pipeline
- `pipeline_exit_maintenance`: Exit maintenance mode for the pipeline

Supported task types for entity-level schedules:

- `entity_start`: Start a specific entity
- `entity_stop`: Stop a specific entity
- `entity_snapshot`: Create a snapshot of a specific entity

#### Maintenance Mode Scheduling

Maintenance mode allows you to schedule when a pipeline enters and exits maintenance mode. This is useful for:

- **Planned maintenance windows**: Schedule regular maintenance periods (e.g., weekends, overnight)
- **System updates**: Automatically enter maintenance mode before system updates
- **Resource management**: Reduce system load during specific time periods
- **Data consistency**: Ensure data consistency during backup or migration operations

**Example: Weekend Maintenance Window**

```yaml
schedules:
  - name: "Weekend maintenance mode - enter"
    description: "Enter maintenance mode every Saturday at midnight"
    task_type: "pipeline_enter_maintenance"
    schedule:
      days_of_week: ["saturday"]
      hour: 0
      minute: 0
    enabled: true
  
  - name: "Weekend maintenance mode - exit"
    description: "Exit maintenance mode every Monday at 6:00 AM"
    task_type: "pipeline_exit_maintenance"
    schedule:
      days_of_week: ["monday"]
      hour: 6
      minute: 0
    enabled: true
```

**Example: Nightly Maintenance Window**

```yaml
schedules:
  - name: "Nightly maintenance - enter"
    description: "Enter maintenance mode every night at 11 PM"
    task_type: "pipeline_enter_maintenance"
    cron_expression: "0 23 * * 1-5"  # Weekdays at 11 PM
    enabled: true
  
  - name: "Nightly maintenance - exit"
    description: "Exit maintenance mode every morning at 6 AM"
    task_type: "pipeline_exit_maintenance"
    cron_expression: "0 6 * * 2-6"  # Tuesday-Saturday at 6 AM
    enabled: true
```

**Note**: When scheduling maintenance mode, ensure that the exit schedule is properly aligned with the enter schedule to avoid leaving the pipeline in maintenance mode indefinitely.

## Advanced Features

### CoreHub Autodiscovery

The bootstrapper includes a CoreHub autodiscovery feature that automatically detects and connects to the CoreHub service without requiring manual configuration of the CoreHub URL. This feature:

- Simplifies deployment by reducing configuration needs
- Makes the system more resilient to network changes
- Falls back to the `CORE_HUB_URL` environment variable if autodiscovery fails
- Provides detailed logging about the discovery process

To override autodiscovery and use a specific CoreHub URL:

```bash
export CORE_HUB_URL="https://your-corehub-instance:1717"
```

### SSL/TLS Support

The bootstrapper supports secure communication via SSL/TLS across all components:

- GluesyncSDK client for WebSocket connections
- CoreHub client for API requests
- Chronos client for scheduling service

SSL features include:

- Automatic URL scheme conversion (HTTP → HTTPS when SSL is enabled)
- Consistent certificate verification settings across all HTTP methods
- Configurable certificate verification (can be disabled in development environments)

Configure SSL using the following environment variables:

```bash
# Enable SSL for all communications
export SSL_ENABLED="true"

# Skip certificate verification (useful in development environments)
export SSL_SKIP_VERIFY="false"
```

When SSL is enabled, all HTTP URLs will be automatically converted to HTTPS.

#### Enabling Scheduling

Scheduling can be enabled in two ways:

1. **Environment Variable**: Set `ENABLE_SCHEDULING=true` (enabled by default)
2. **Command Line Flag**: Use the `--enable-scheduling` flag when running the script

```bash
python create_all_entities.py --pipeline <pipeline_id> --enable-scheduling [...other args]
```

Note: The Chronos service must be running and accessible at the URL specified by the `CHRONOS_URL` environment variable (default: `http://gluesync-chronos:8000`).

### Usage of create_all_entities.py

The `create_all_entities.py` script is used to create all the entities in the CoreHub. It will create the entities based on the given settings from the `table-list-template.yaml`, such as:

- Schemas
- Tables
- Columns definition
- Custom properties

To run the script, use the following command:

```bash
python create_all_entities.py --pipeline <pipeline_id> --source-schema <source_schema> --target-schema <target_schema> --source-type <source_agent_type> --target-type <target_agent_type> --yaml-file <path_to_yaml_config> --token <auth_token> [--skip-errors] [--chunk-size <number>]
```

Parameters:

- `--pipeline`: Required. The ID of the pipeline to create entities for
- `--source-schema`: Required. Source schema name
- `--target-schema`: Required. Target schema name
- `--source-type`: Required. Source agent type (e.g., `RDBMS` for RDBMSs, `NoSQL` for NoSQL databases)
- `--target-type`: Required. Target agent type (e.g., `NoSQL` for NoSQL databases, `RDBMS` for RDBMSs)
- `--yaml-file`: Required. Path to the YAML configuration file
- `--token`: Required. Authentication token for API access
- `--skip-errors`: Optional. Continue execution even if errors occur
- `--chunk-size`: Optional. Number of entities to process in each chunk (default: 50)

Accepted values for `source-type` and `target-type`:
- `RDBMS` (for any RDBMS)
- `NoSQL` (for NoSQL databases, Kafka, AWSS3, etc.)

Available environment variables:
- `CREATE_TABLE_IF_NOT_EXISTS`: Create table if not exists (default: `true`). It applies to SQL targets only. A backup exported by the Automator creates its target tables too: the table is made of the target columns its `columns:` rows write (see the notes on exported rows below), and a table whose creation fails is refused: its entity is not created and the run fails. A table the target reports columns for is used as it is, whatever the failed creation said.
- `CORE_HUB_URL`: URL of the CoreHub service (default: `https://localhost:1717`)
- `DEFAULT_PASSWORD`: Password for authentication (default: `admin`)
- `TARGET_TYPE`: Target agent type (default: `NoSQL`)
- `ENTITY_START_TIMEOUT`: Entity start timeout (default: `4`)
- `ENABLE_SCHEDULING`: Enable scheduling (default: `true`)
- `USE_SDK`: Use SDK (default: `false`)
- `SSL_ENABLED`: Enable SSL (default: `false`)
- `SSL_SKIP_VERIFY`: Skip SSL verification (default: `false`)
- `CHRONOS_URL`: URL of the Chronos service (default: `http://gluesync-chronos:8000`)

## Importing a backup into a new Gluesync (remap, dry run, safety options)

All of these are off by default: without them `create_all_entities.py` behaves as before (Core Hub < 2.3 included).

| Flag | Env variable | What it does |
|---|---|---|
| `--remap FILE` | `GS_IMPORT_REMAP` | remap.yaml (below) with schema/table/entity/group/agent renames |
| `--schema-map SRC=DST`, `--target-schema-map`, `--table-map [SCHEMA.]SRC=DST`, `--target-table-map`, `--group-map`, `--agent-map`, `--entity-prefix`, `--entity-suffix` | | same renames on the command line (repeatable, win over the file) |
| `--dry-run` | `GS_IMPORT_DRY_RUN` | reads Core Hub, validates, prints the plan, writes nothing (any POST/PUT/DELETE is blocked). Exit code 1 if something would fail |
| `--no-validate` | `GS_IMPORT_NO_VALIDATE` | skip the pre-flight check of the YAML against the discovered tables |
| `--strict-validate` | `GS_IMPORT_STRICT_VALIDATE` | stop before writing when validation finds issues (default: warn and go on) |
| `--allow-offline-entities` | `GS_IMPORT_ALLOW_OFFLINE` | source DB unreachable: build entities from the YAML columns. **REFUSED by Core Hub 2.3.1 when the agents are unreachable** (400 "a modified entity is saved only when its keys can be checked", VERIFIED): bring the agent DBs up (or point the agents at a reachable DB, see agent overrides below) |
| `--no-discovery` | `GS_IMPORT_NO_DISCOVERY` | never call discovery, always use the YAML. Same Core Hub 2.3.1 refusal when the agents are unreachable |
| `--allow-missing-tables` | `GS_IMPORT_ALLOW_MISSING_TABLES` | a YAML table missing on the source (or an unreachable source) still gets its entity, built from the YAML; columns without a type are skipped with a warning; source tables are never created; the target table is created under `CREATE_TABLE_IF_NOT_EXISTS` or reported as pending. With unreachable agents Core Hub 2.3.1 refuses the entity (400, VERIFIED). **UNVERIFIED: whether Core Hub accepts/starts such an entity has not been tested on a live hub** |
| `--on-existing skip\|fail\|update` | `GS_IMPORT_ON_EXISTING` | entity already in the pipeline. `update` (resend with the same entityId) is UNVERIFIED on a live hub |
| `--corehub-version X.Y.Z` | `COREHUB_VERSION` | version to assume when `GET /version` is unreadable |
| | `CORE_HUB_GET_RETRIES` (default 2), `CORE_HUB_RETRY_BACKOFF` (s), `CORE_HUB_TIMEOUT`, `CORE_HUB_CONNECT_TIMEOUT` | GET retries (connection errors / 5xx only) and request timeouts |

The process now exits with code 1 when any entity fails.

remap.yaml:

```yaml
schemas: {OLD_SRC: NEW_SRC}          # source schema (YAML top-level key)
targetSchemas: {OLD_TGT: NEW_TGT}    # also rewrites per-table targetSchema
tables: {OLD_SRC.T1: T1_NEW}         # source table
targetTables: {OLD_SRC.T1: t1_new}   # target table (custom.name)
groups: {g1: g2}
agents: {old-agent-id: new-agent-id}
entityPrefix: new_
entitySuffix: ""
```

Other behaviour:
- Per-table target schema: an exported table carries `targetSchema` when it differs from its schema's `target`; the import creates those entities with that schema. The snapshot command is not rewritten per table (a warning says so).
- Target schema inference: a table with no explicit `targetSchema` whose snapshot commands all name one other schema (e.g. `SELECT ... FROM TGT02.X`) is created in that schema; each one is listed in the summary warnings. Disable with `--no-infer-target-schema` or `GS_IMPORT_INFER_TARGET_SCHEMA=false`. An explicit `targetSchema` always wins.
- Fan-in (several source tables into one target table): a table the import creates gets the union of the feeders' columns (peer-only columns nullable) with the widest safe type (char lengths, numeric precision/scale, integer width). Types no type safely holds (e.g. datetime vs varchar) keep this feeder's type and are warned. An existing table is never ALTERed: missing columns are reported.
- Keys (R12.1): YAML keys that contain the source primary key plus more columns are a warning and are kept; `--strict-validate` refuses them.
- `--use-ssl` defaults to the `--base-url` scheme (https = on); `--no-use-ssl` forces it off. `--resume-from-pipeline` needs `--resume-pipeline-id` (or `GS_IMPORT_RESUME_PIPELINE_ID`).
- `entityName` is matched by the source table (and the current schema first), deterministically. `orderIndex` of exported columns is informative only.
- UDFs: with `UDF_PATH` only that folder is searched; otherwise the workspace, and two matching files are an error. A missing UDF fails loudly.
- Automator archive import: `GS_IMPORT_ON_EXISTING_PIPELINE=suffix` (default, adds a suffix) or `fail`; a pipeline left half-created is reported with its id and agents; `GS_IMPORT_CLEANUP_ON_FAILURE=true` deletes it (DELETE route UNVERIFIED on a live hub). Zip members escaping the extraction folder are refused.
- Unreachable agent database during an Automator archive import: Core Hub validates the DB connection when credentials are set and answers 500 ("Failed to initialize pool ... Connection refused", after ~76 s) when the host is unreachable (VERIFIED on Core Hub 2.3.1). By default the import stops there, as before. With `GS_IMPORT_CONTINUE_ON_CREDENTIALS_FAILURE=true` a credentials PUT failing on a connection error or a 5xx is logged, the agent is listed as **credentials pending** (pipeline id, agent id, type, tag), the other agents are still bound and the specific configuration is still sent (a refusal of it is recorded, not fatal). Entities are then built from the backup YAML without discovery when the SOURCE agent is pending; target tables are created only when the TARGET agent's credentials were accepted. The pipeline is left in draft (not marked configuration completed) and the import summary tells you to re-enter the credentials in Core Hub. A 4xx still stops the import. **Core Hub 2.3.1 refuses them** (specific configuration refused until the agent DB is initialized, entities refused with 400 "a modified entity is saved only when its keys can be checked"; VERIFIED): on 2.3.1 this option only leaves a draft pipeline to resume later (below). The credentials PUT has its own read timeout, never below `CORE_HUB_CREDENTIALS_TIMEOUT` (default 120 s).
- DBMoto converter: template schemas match exactly unless `TEMPLATE_SUBSTRING_MATCH=true`; a second schema never overwrites a written file; `DBMOTO_REMAP` applies a remap.yaml. A converted YAML is deployed manually with `create_all_entities.py --yaml-file ...`.


### Backup import from the command line, agent connection overrides, resume

`python -m automator_app.import_backup` runs the Automator's **Import All** on a backup ZIP (Export All or a full pipeline backup) without the UI. The Core Hub password is read from an environment variable only (`--password-env`, default `GS_COREHUB_PASSWORD`). Works with Core Hub < 2.3 too: it only uses the routes the import already used.

| Flag | Env variable | What it does |
|---|---|---|
| `--base-url URL` | `GS_COREHUB_URL` | Core Hub (default `https://localhost:1717`) |
| `--username U` | `GS_COREHUB_USERNAME` | default `admin` |
| `--password-env VAR` | `GS_COREHUB_PASSWORD` | variable holding the Core Hub password |
| `--storage-key-env VAR` | `GLUESYNC_STORAGE_KEY` | variable holding the storage key the backup was sealed with (the key typed for its export, else the one of the Core Hub that exported it: its `secrets-warnings.txt` says when a key typed sealed it), to open its sealed secrets (default: `GLUESYNC_STORAGE_KEY`, else the `storageKey` of `bootstrap-core-hub.json`) |
| `--use-ssl`, `--skip-verify` | | HTTPS, and no certificate check (self-signed) |
| `--no-create-tables`, `--no-scheduling` | | as the Automator preferences |
| `--agent-overrides FILE` | `GS_IMPORT_AGENT_OVERRIDES_FILE`, `GS_IMPORT_AGENT_OVERRIDES` (inline JSON) | change the agents' connection before it is sent |
| `--resume-pipeline-id ID` | `GS_IMPORT_RESUME_PIPELINE_ID` | resume an existing pipeline |
| `--resume-from-pipeline OLD_ID` | `GS_IMPORT_RESUME_FROM_PIPELINE` | backup pipeline to resume from, when the ZIP has several |
| `--on-existing skip\|update\|fail` | `GS_IMPORT_ON_EXISTING` | entities that already exist (a resume defaults to `skip`) |

Exit code: `0` every pipeline fully imported, `2` partial (a pipeline was created/resumed but some entities failed or were not created), `1` nothing imported or the request was refused. The entity script (`create_all_entities.py`) keeps its exit codes from before: `0` even when single entities fail (they are listed in its result and log), `1` only when the run itself stops (no result, validation failed, an existing-entity listing under `onExistingEntity`/resume could not be read, or a `--dry-run` found failures); `import_backup` derives `0`/`1`/`2` from the report, not from that exit code. The env variables also apply to the Automator UI's Import All (the route also accepts the form fields `agent_overrides` and `resume_pipeline_id`).

**Sealed secrets.** An export with "Include secrets" writes each secret sealed (`enc:v1:`), bound to a Core Hub storage key: the one given for the export, else the one of the Core Hub that made the export and sealed them (the SMTP password and the OIDC client secret too). Without "Include secrets" they are masked (the OIDC client secret blank, which Core Hub reads as "keep the one you have" while its OIDC is enabled: a disabled configuration restored so loses its client secret, so export with "Include secrets" to keep it). Never in clear, with one exception: the webhooks (`webhooks.yaml` of the full Core Hub backup, and `GET /api/export/webhooks`; see below). The import opens them only with the key given for the job, the one they were sealed with: the `storageKey` form field of the Automator's import routes (Import All, Validate, Customize, the full-backup and OIDC restores), or, for the headless importer, the variable `--storage-key-env` names, else the key configured on the Automator (`GLUESYNC_STORAGE_KEY`, else the `storageKey` of `bootstrap-core-hub.json`): whoever runs it holds that key. The web UI and the API never open them with the configured key, whatever the session: the Automator's login takes any Core Hub, so anyone who can reach it could otherwise have the secrets opened and sent to a host of their choice. A web import without a key says so. `GLUESYNC_STORAGE_KEY` is never an agent password: a `passwordRef`/`passwordEnv` naming it is refused. Otherwise it sends them sealed to a Core Hub that can open sealed secrets (one with the metadata export, the one with `POST /metadata/secrets/seal`; which Gluesync release ships it is not decided) signed in as a SUPER_ADMIN, which opens them itself (agent credentials, specific configuration, SMTP password, OIDC client secret). A key given that does not open one of them, left for Core Hub to open, is said so in the summary and the warnings of the import, its analysis, preview and validation: they were sealed with another key, perhaps one typed for the backup's export (its `secrets-warnings.txt` says so), and Core Hub refuses them, once the pipeline is created, unless that key is its own storage key; when the backup's `secrets-warnings.txt` says that a key typed for its export sealed it and the import does not open everything (no key given, or the one given does not open a value), a warning says so before anything is created. Otherwise each one counts as masked (below). A Courier header value opens only with the key (Core Hub does not open those): without it the header is restored masked, even into the Core Hub that made the backup. An OIDC client secret that is not opened is sent blank (Core Hub keeps the one it has while its OIDC is enabled). An SMTP password that is masked, missing or not opened is sent blank, never left out (Core Hub refuses SMTP settings without a password): Core Hub keeps the one it has only for the server, port, connection security and user it was entered for, so settings restored for another login are stored without a password, and the restore says so (it reads Core Hub's SMTP settings before replacing them). A secret masked by the export (exactly `*******`, the only mask an export ever wrote, or Core Hub's `<hidden>`; any other run of asterisks is a value someone typed, as Core Hub reads it) is never sent to Core Hub, as the mask nor as Core Hub's placeholder `<hidden>`. The password can be given as for a masked backup (the Customize step, `agent_passwords`, `passwordRef`, `GS_IMPORT_AGENT_PASSWORD_<TAG>`); any other secret (`trustStorePassword`, `keyStorePassword`, `certificatePassword`, `connectionString`, a secret of the custom credentials or of the specific configuration) is written into `agents-config.yaml` (custom credentials also through the overrides' `customHostCredentials`). Without them Import All, Validate, the Customize import (that pipeline) and the headless importer refuse it before anything is created, naming each field, why, and how to give it, on every Core Hub: the import creates the agents it binds, and Core Hub 2.3.3.0 and later refuses a placeholder it has no stored value for, as a new connection or a new specific configuration has none, while an older one would store the placeholder as the secret itself.

**Storage key in the web UI and the API.** With "Include secrets", a storage key given for the export (the optional "Core Hub storage key" field of the Export card, typed twice: the page starts the export only when both entries match, as a key mistyped would seal secrets that open nowhere, and the second entry is a masked text field rather than a password field, so that a strong password the browser suggests, accepted by mistake, fills the first entry only and the export is refused; `storage_key` in the JSON body of a POST export route) seals the secrets in the Automator, with that key, and Core Hub is not asked to seal them: give it to move pipelines to an installation with another storage key, or to export from a Core Hub that cannot seal secrets (one without the metadata export). The export then says, once it has sealed a value with it (an export that sealed nothing says nothing of the key), that its values open only with exactly that key (Core Hub opens them only if it is its storage key), and, when the key typed is the public default one, that anyone can open them. Without a key, Core Hub seals them with its own key (a Core Hub that can seal secrets, one with the metadata export, signed in as a SUPER_ADMIN); when it cannot (a Core Hub without the metadata export, another role, a Core Hub that could not be asked) they are masked, and when one of its seal calls fails the values of that call and every secret after it in the export are masked; the export says why (export again to have them sealed). The key configured on the Automator (`GLUESYNC_STORAGE_KEY`, `bootstrap-core-hub.json`) never seals an export, as it never opens one in the web UI or the API: the Automator's login takes any Core Hub, so a fake one that says it cannot seal would otherwise have texts of its choice sealed with that key (to guess it offline) and learn from the warnings whether it is the public default; and a key typed to move pipelines elsewhere would silently lose to the key of the Core Hub that seals. Nor does a command-line tool seal with a storage key (the headless importer only imports, `ai_settings.py export --include-secrets` seals with a passphrase of its own, and `courier_export.py --include-secrets` prints the Courier header values as Core Hub gives them, see above), so nothing seals with the configured key. The whitespace around a key (typed, in the variable or in the file) is not part of it: ASCII whitespace only (spaces, tabs, line breaks, vertical tabs, form feeds), any other character (a no-break space) is part of the key. A Core Hub with the metadata export strips the same six characters, and only those, before it derives the key of that export, so a key written with such whitespace around it in its `bootstrap-core-hub.json` still matches the same key typed without it, and one with a no-break space around it is another key on both sides. One export has one salt: each seal call to Core Hub after the first names the salt of its first answer (an import derives at most 16 keys). Core Hub shows the secrets to a SUPER_ADMIN only: exported by another user they are masked whatever the key, and the export says how many. The page sends the field as `storage_key` (`storageKey`, the name the import routes take, is taken too: both, with different keys, are refused with 400) in the JSON body of `POST /api/export/pipeline/{id}`, `POST /api/export/pipeline/{id}/full`, `POST /api/export/all-pipelines`, `POST /api/export/smtp`, `POST /api/export/oidc` and `POST /api/export/full-backup` (`{"include_secrets": true, "storage_key": "..."}`); the GET routes take no key: Core Hub seals for them, or the secrets are masked. What an export could not do with its secrets, and the webhook secrets it holds in clear, are listed in `secrets-warnings.txt` (or YAML comments) and in the `X-Gluesync-Export-Warnings` response header (a JSON list), which the page shows next to the download; a JSON answer (`GET /api/export/smtp`, `/oidc`, `/webhooks`) has the header only. The import card has an optional "Core Hub storage key the backup was sealed with" field: the key typed for its export, else the `storageKey` of the Core Hub that exported it (the backup's `secrets-warnings.txt` says when a key typed sealed it). It is sent as the `storageKey` form field of Customize (`/api/import/analyze`, `/api/import/preview` body, `/api/import/all`), Validate and Import All. A key is kept in memory for that one request, hidden from the logs while it runs, and never stored, echoed or written into the plan; a `storage_key`/`storageKey` in a URL is refused (400).

**Webhooks: the exception.** The full Core Hub backup (`/api/export/full-backup`) writes `webhooks.yaml` as Core Hub gives it, so each webhook's signing secret (`webhookSecret`), custom header values (an `Authorization: Bearer ...` header) and URL are in clear, with or without "Include secrets", and so is the JSON answer of `GET /api/export/webhooks`. They cannot be sealed or masked yet: Core Hub's webhook PUT neither opens a sealed value nor keeps the stored secret of one sent back masked (it saves the list as it receives it), so the restore would replace them with the sealed text or the mask. The webhooks' delivery logs and dead letters go with them as Core Hub gives them, and the error message of a delivery that failed can quote the URL Core Hub's HTTP client could not reach (`Request timeout has expired [url=https://.../in?token=..., ...]`), for as long as Core Hub keeps them (by default 7 days, 30 for the dead letters; the backup carries the latest 50 of each list), even after that webhook was deleted or its URL changed. Whenever the webhooks carry at least one signing secret, custom header value, or URL with a user part (`https://user:password@...`, or a user alone: `https://TOKEN@...`) or a query string (`?token=...`), or such a URL is quoted by the error message of a delivery log or dead letter, the export says how many: the full backup in `secrets-warnings.txt` and in `X-Gluesync-Export-Warnings`, `GET /api/export/webhooks` in `X-Gluesync-Export-Warnings` only (it has no file). Keep `webhooks.yaml`, and so the backup, as a secret. No warning when there is no webhook, or none carries one; but a URL can be a credential by its path alone (Slack, Teams, Discord), which no warning can tell, so keep the webhooks as a secret in any case. The Automator's debug log hides these values (the signing secret, every custom header value, the user part, path and query string of a webhook's URL and of a URL quoted by the error message of a delivery: the path too, as no rule can tell a credential there apart). Besides, `users.yaml` of the full backup always carries the password hash of every user (Core Hub gives them to a SUPER_ADMIN, and the restore needs them): hashes, not clear text, but open to offline guessing, so the full backup is to be kept safe in any case.

**Changed: `GET /api/export/smtp`, `GET /api/export/oidc` and the full Core Hub backup.** They used to ask Core Hub for the secrets in any case, and returned the SMTP password and the OIDC client secret in clear to a SUPER_ADMIN (in `smtp.yaml` and `oidc.yaml` of the full backup too). Now the SMTP password is masked (`*******`) and the OIDC client secret blank (when it is restored, Core Hub keeps the one it has only while its OIDC is enabled: a disabled configuration loses it, and an enabled one restored into a Core Hub without OIDC enabled is refused, as Core Hub needs a client secret then), unless `include_secrets=true` is given (`?include_secrets=true`, or `"include_secrets": true` in the body of the POST variant): then they are sealed, or, when nothing seals them, masked (the SMTP password, `*******`) or blank (the OIDC client secret), and the response says why in `X-Gluesync-Export-Warnings`. A script that read the clear values from these routes gets them no more: export them with `include_secrets` and restore the sealed values through the Automator (the OIDC restore, `POST /api/import/oidc`, for the OIDC configuration; the SMTP settings within a backup the Automator restores: the full Core Hub backup, from `smtp.yaml`, or Import All of an Export All or pipeline backup, from `global-config.yaml`; the Automator has no SMTP-only restore route), which opens them or has Core Hub open them, or send them sealed to a Core Hub that can open sealed secrets, one with the metadata export (`PUT /global-config/smtp`, `PUT /oidc/configuration`), which opens them itself.

**Agent connection overrides.** A JSON object keyed by agent tag (case-insensitive) or agent id (the id wins); fields `host`, `port`, `database` (or `databaseName`), `username`, `passwordEnv`, `customHostCredentials`. Passwords are never written in the JSON (refused): they come from `GS_IMPORT_AGENT_PASSWORD_<TAG>` (tag upper-cased, other characters `_`, e.g. `GS_IMPORT_AGENT_PASSWORD_MSSQL_CT`) or the variable named by `passwordEnv`; the log says only which variable was used. An unknown tag/id stops the import (400) before anything is sent, listing the backup's agents. Fields not listed keep the backup value (the agent's connection name is not changed). `customHostCredentials` is laid over the agent's custom credentials: a map is merged key by key, so an override names only what it changes, at any depth (`{"databricks": {"customHostCredentials": {"oauth": {"clientSecret": "..."}}}}` fills in the secret a masked backup left out and keeps the other keys of `oauth`; a nested map used to replace the backup's whole map); any other value replaces the backup's. A top-level key named `password`, `pwd` or `pass` is refused (that is the agent password, given through the variables above); a nested one is taken. The log shows a value given for a secret the backup does not hold as `***`, whatever its key, and a secret by its key name masked, at any depth.

```json
{"mssql-ct": {"host": "host.docker.internal", "port": 1433, "database": "demo", "username": "sa"}}
```

**Resume.** When an import left a pipeline in place (e.g. credentials refused, now fixed in Core Hub), `--resume-pipeline-id` restores the backup into that pipeline: no pipeline, agent, certificate or credentials is created or sent, users/notifications/access are not restored; the agents' specific configuration is sent again (`PUT /pipelines/{id}/agents/{agentId}/config/specific`, agents matched by type, then tag), the function collection is restored (a refusal is a note, it may already be installed), then entities (existing ones skipped) and UDFs.

**Agents not reachable.** When an agent's credentials are refused (credentials pending), no entity of that pipeline is sent: Core Hub refuses each one while the agents are unreachable. They are counted as not attempted (not failed) and `GS_IMPORT_ATTEMPT_ENTITIES_WHEN_PENDING=true` sends them anyway (previous behavior).

**Import report.** The Automator result and the CLI print a short report, each fact once, e.g.:

```
PARTIAL: Synth1MSSQL (e61466b6) - 0 of 58 entities created (58 not attempted: agents not reachable).
Source ibm-iseries: can't connect to database (Connection refused) - specific configuration not saved.
Target mssql-ct: can't connect to 192.0.2.10:1433 (timed out) - specific configuration not saved, target tables not created.
Next: fix connections (overrides file or Core Hub UI), then resume with GS_IMPORT_RESUME_PIPELINE_ID=e61466b6 - or delete the pipeline.
```

The agent reason comes from Core Hub's `exceptionMessage`; the full requests and responses are in the debug log. The entity total counts each table once (whitelist and `custom` together, less the blacklist).

**K9 and unknown target keys.** K9 (no extra `targetKeys` next to the keys inherited from the source primary key) is enforced locally only when discovery confirms the target table has no primary key. When the target key cannot be read (no discovery, credentials pending, table missing) it is a warning and Core Hub decides; `--strict-validate` restores the refusal. With a physical target primary key, `targetKeys` must name exactly its columns (R12.2). Keys are never dropped.

**Condensed errors.** The same entity error on many tables is reported once with a count, e.g. `K9: targetKeys names COL0004 ... x9 tables (SCH01.TAB001, SCH02.TAB001, SCH03.TAB001, ...)`.

**Summary.** The import reports `Pipelines fully imported: N; partially imported: M.` with, per pipeline, entities created / failed / skipped; a pipeline whose entities were not created is reported as PARTIAL, never as imported, and the UI shows the import as failed.

```bash
cd /path/to/gluesync-bootstrapper && source .venv/bin/activate
export GS_COREHUB_PASSWORD='...'                 # Core Hub admin password
export GS_IMPORT_AGENT_PASSWORD_MSSQL_CT='...'   # password of the mssql-ct agent's DB
python -m automator_app.import_backup backup.zip --base-url https://localhost:1717 --username admin \
    --use-ssl --skip-verify --agent-overrides overrides.json
echo "exit $?"
# then, for a pipeline reported PARTIAL (its id is in the summary):
python -m automator_app.import_backup backup.zip --base-url https://localhost:1717 --username admin \
    --use-ssl --skip-verify --agent-overrides overrides.json \
    --resume-pipeline-id <PIPELINE_ID> --resume-from-pipeline <BACKUP_PIPELINE_ID>
```

## Requirements

- Source database system (e.g., MS SQL Server)
- Target database system (e.g., Couchbase)
- Proper network connectivity between source and target systems

## Unlocked Schema Feature

### Overview

The unlocked schema feature allows tables to have different column counts and data types between source and target systems. This is particularly useful when:

- The target has additional columns not present in the source
- Data types need to be transformed differently than standard mappings
- Complex transformations are required that go beyond simple column mappings

### Configuration

To enable unlocked schema for a table, add the `unlockedSchema: true` flag in the table configuration:

```yaml
ARTICLES:
  keys: [ID]
  name: ARTICLES
  unlockedSchema: true  # Enable unlocked schema
  customProperties:
    target:
      # UDF is mandatory for unlocked schema tables
      udf:
        - name: UDF_ARTICLES_TRANSFORM
          type: java
```

### Important Notes

1. **UDF is Mandatory**: When using unlocked schema, a User Defined Function (UDF) is required to handle the data transformation between source and target
2. **Column Mappings**: Column definitions can be omitted or partial when using unlocked schema, as the UDF handles the actual mapping
3. **Validation**: The system will validate that a UDF is defined for any table with `unlockedSchema: true`

### Technical Details

When unlocked schema is enabled:

- The `columnsMappingMatrix` contains a single entry that pairs the tables and names no column (`sourceColumnId: 0` and `targetColumnId: 0` before Gluesync 2.3, empty `sourceColumnIds` and `targetColumnIds` from 2.3)
- The `tablesWithUnlockedSchema` array includes the target table ID
- Column and data type validation is bypassed, delegating all transformation logic to the UDF

### Example Use Case

Consider a scenario where:

- Source has columns: `ID`, `ARTICLE_NAME`, `DESCRIPTION`
- Target needs columns: `ID`, `CURRENCY` (with `ARTICLE_NAME` and `DESCRIPTION` excluded)

With unlocked schema, the UDF can:

1. Map only the `ID` field
2. Add a default or calculated value for `CURRENCY`
3. Exclude unwanted source columns

This flexibility is not possible with standard locked schema where column counts and types must match.

## Target-Only Columns

### Overview

Target-only columns are fields that exist only in the target system but not in the source. This feature is **only supported with unlocked schema** and allows you to have additional columns in the target that are populated by UDFs.

### Requirements

⚠️ **Important**: Target-only columns require `unlockedSchema: true` to be set for the table. They are not supported with locked schema (default).

### Use Cases

- **Metadata fields**: Adding sync timestamps, processing status, or audit trails
- **Calculated fields**: Derived or computed values not present in source
- **System fields**: Internal identifiers or tracking information
- **Extended attributes**: Additional business data specific to the target system

### Configuration

Target-only columns can be declared using the `targetOnlyColumns` field in your table configuration when `unlockedSchema: true` is set. The feature supports two formats:

#### Simple Format (Recommended)

```yaml
ARTICLES:
  unlockedSchema: true
  targetOnlyColumns:
    - CURRENCY
    - CREATED_AT
    - PROCESSING_STATUS
```

#### Object Format (Required for complete column specification)

```yaml
ARTICLES:
  unlockedSchema: true
  targetOnlyColumns:
    - name: CURRENCY
      type: varchar
      dataLength: 10
      numericPrecision: 0
      numericScale: 0
      isNullable: false
    - name: CREATED_AT
      type: datetime
      dataLength: 19
      numericPrecision: 0
      numericScale: 0
      isNullable: false
```

### Column Discovery Behavior

The system implements intelligent column discovery for target-only columns:

1. **Discovered Columns Priority**: If a target-only column matches an existing discovered column from the target table, the system uses the discovered column's properties (type, dataLength, numericPrecision, numericScale, isNullable) instead of the user-defined ones.

2. **User-Defined Fallback**: If a target-only column is not found in the target table, the system uses the user-defined properties.

3. **Validation**: If a target-only column is not found in the target table and no complete user-defined properties are provided, the system throws an error requiring all properties to be specified.

This behavior ensures that:

- Existing target table structures are respected when possible
- Users have full control when defining new columns
- The system maintains data integrity and consistency

### Example Usage

```yaml
ARTICLES:
  unlockedSchema: true
  targetOnlyColumns:
    - CURRENCY  # Will use discovered properties if column exists, otherwise defaults
    - name: CREATED_AT  # Must specify all properties since column doesn't exist
      type: datetime
      dataLength: 19
      numericPrecision: 0
      numericScale: 0
      isNullable: false
  customProperties:
    target:
      udf:
        - name: UDF_ARTICLES_TRANSFORM
          type: java
```

### Technical Details

- **Column IDs**: Target-only columns receive sequential IDs following the mapped source columns
- **Column Mapping**: In `columnsMappingMatrix`, target-only columns have no entry of their own with an unlocked schema (its single entry pairs the tables); in a MultiTable chain on Gluesync 2.3 each one has an entry with no source column and needs an `expression` (a field function that produces its value), or the chain is refused. A `{target, expression}` row in the table's `columns:` does the same and is what the export writes; use it for a target primary key no source feeds, which the key rules check before the target-only columns are added
- **Discovery Priority**: If a target-only column exists in the target table, discovered properties are used over user-defined ones
- **Required Fields**: When using object format, you must specify: `name`, `type`, `dataLength`, `numericPrecision`, `numericScale`, `isNullable`
- **Default Values**: When using simple string format, defaults are: `varchar` type, `dataLength: 1024`, `numericPrecision: 0`, `numericScale: 0`, `isNullable: false`
- **UDF Integration**: UDFs can populate these columns with calculated values or metadata

### Important Notes

1. **Requires Unlocked Schema**: Target-only columns are only supported when `unlockedSchema: true` is set
2. **UDF is Mandatory**: Since target-only columns work only with unlocked schema, a UDF is always required
3. **Target-only columns are added after all source-mapped columns in the target definition**
4. **Required Fields for Object Format**: When using object format, you must specify: `name`, `type`, `dataLength`, `numericPrecision`, `numericScale`, `isNullable`
5. **Discovery Priority**: If a target-only column exists in the target table, the system uses discovered column properties over user-defined ones
6. **These columns can be populated through UDF transformations**
7. **In a MultiTable chain on Gluesync 2.3, give each target-only column an `expression`: no source column feeds it, so CoreHub needs a field function that produces it**

## Logical Partitions

### Overview

Logical partitions allow Gluesync to break very large tables into deterministic ranges during snapshot operations. When enabled, the bootstrapper automatically asks CoreHub to compute optimal ranges for the specified column and patches the entity configuration with those ranges so that snapshots can execute in parallel.

### Configuration

Declare the partition column under `customProperties.source.partitions`. Two formats are supported:

#### Simple format (defaults to 10 partitions)

```yaml
ORDERS:
  customProperties:
    source:
      partitions: "ORDER_ID"
```

#### Extended format (custom partition count)

```yaml
ORDERS:
  customProperties:
    source:
      partitions:
        column: "ORDER_ID"
        maxPartitionsNumber: 20
```

### Execution Flow

1. The bootstrapper creates the entity without `partitionSettings`.
2. After creation, it retrieves the definitive `entityId` from CoreHub.
3. For each table that declared `partitions`, it calls:
   - `POST /pipelines/{pipelineId}/config/entities/{entityId}/computed-logical-partitions`
   - Body: `{"maxPartitionsNumber": <value>, "column": { id, name, table, type }}`
4. Using the returned `partitions` array (`id`, `startValue`, `endValue`), it issues a second `PUT /config/entities` containing the full `partitionSettings` only for that entity.

If the computation fails or returns an empty list, the bootstrapper logs a warning and, unless `--skip-errors` is set, aborts the run to avoid creating an entity with an invalid configuration.

### Default Maximum

The number of partitions defaults to **10** and can be overridden globally with the `MAX_LOGICAL_PARTITIONS` environment variable:

```bash
export MAX_LOGICAL_PARTITIONS=15
```

Per-table overrides take precedence via the extended YAML format.

### Example Request Sequence

```text
POST /pipelines/{pipelineId}/config/entities/{entityId}/computed-logical-partitions
{ "maxPartitionsNumber": 10, "column": { ... } }

PUT /pipelines/{pipelineId}/config/entities
{ "entities": [ { "entityId": "...", "agentEntities": [... partitionSettings ...] } ] }
```

### Notes

- Only single-table entities support logical partitions at the moment.
- The partition column must exist in the discovery metadata; otherwise the bootstrapper logs a warning and skips the feature for that table.
- Computed ranges are stored in Gluesync so that subsequent snapshots reuse the same configuration without recomputation.
- The export writes the partition column back as `customProperties.source.partitions`, so a restore partitions the same column. The computed ranges are never exported. Core Hub does not store the maximum number of partitions that was asked for, so the number of computed ranges stands for it: a table that has exactly the default number (10, or `MAX_LOGICAL_PARTITIONS`) exports the plain column name, any other count exports `{column, maxPartitionsNumber}`. A column with fewer distinct values than the maximum therefore restores with that smaller maximum.
- On a NoSQL target (Couchbase, MongoDB) the columns of an entity come from the source and the YAML, not from the collection: a NoSQL target infers its columns from the documents it holds (an int is `number`, a field that is always null has no type, every field is not nullable), so a restore onto a collection that already has documents no longer changes the column types, nullability or lengths. Only the column ids and the spelling of the names are taken from the collection. A `type` on an exported mapping row that the target advertises is restored as written.
- An exported mapping row also carries `targetPosition`, the position of its target column in its table (0 when the target reports none), and a `type` the target advertises wins over the type the target reports for the existing column (Cassandra reads `varchar` back as `text`). A restore gives the target column that position and type, so an entity comes back as exported; a row without `targetPosition` (an older export) takes the position the target reports, else the one of its source column. `ordinalPosition` is the place of the source column in the table, not where the entity stores it.
- An exported mapping row also carries `targetIsNullable`, the nullability of its target column. A target that has no nullability (DynamoDB reports every column not nullable) does not give back what the entity had, so a restore onto a SQL target gives the column the exported value; a row without it (an older export) takes the nullability the target reports, else the one of its source column. A NoSQL target keeps taking the nullability of the source column.
- A restore onto a target table that does not exist creates it from the exported rows, with the columns the entity is built with: one per target a row writes (`target: []` writes none, a list `source` is one column, a row without `source` is a column a field function writes), named as the row names it and sorted by `targetPosition` (else `ordinalPosition`, a row with neither goes last). The type is the row's `targetDataType`, else its `type` when the target advertises it, else the type the discovered source column maps to. The length, precision and scale are those of the source column, a character length of 0 becoming 1024; an export also writes `targetDataLength` (only for a length type such as `VARCHAR2`, `CHAR`, `RAW`) and `targetNumericPrecision` and `targetNumericScale` (only for a type that is neither a length type nor a date, time, timestamp or interval type) on a row whose target column has other ones than its source column; for a date, time or timestamp column `targetNumericPrecision` is its fractional-seconds precision (the column's `datetimePrec`, 0 included), written when the target column states one and the source column is not a date or time column with the same. A column no source feeds writes the `dataLength`, or the `numericPrecision` and `numericScale`, its type has when they are not 0 (for a date, time or timestamp column its fractional-seconds precision as `numericPrecision`, 0 included, when it states one), and its `targetPosition`: a restore creates the column with those, in that place. A restore sends the precision of a date, time or timestamp column as its fractional-seconds precision (`datetimePrec`, never as a number of digits), a size in `targetDataType` such as `datetime2(3)` winning over it; a row that states none keeps the precision of its date or time source column, else the default of the target. The lengths and scales a target reports for other types (an Oracle `NUMBER` has a byte length of 22, a `TIMESTAMP(6)` a length of 11 and a scale of 6) are not exported. The nullability is `targetIsNullable`, else the one of the source column (a column no source feeds is nullable); a column is a primary key when its row says `isPK`, or `keys` names its target or source column.
- On a source with no schema (MongoDB, Cosmos DB, Couchbase, DynamoDB; `sourceType: NoSQL`) the agent infers the columns by sampling documents, so the position it reports depends on the data at restore time. A restore therefore gives the source columns the order of the `ordinalPosition` of the exported rows: the listed columns take, in that order, the positions discovery reports for them (keeping the numbering of the agent), so the entity and the order of its `columnsMappingMatrix` come back as exported. A discovered column no row lists keeps its discovered position, and a row naming a column discovery does not return gets none; both are logged as warnings. A SQL source keeps the positions discovery reports, which are the ordinals of the database.
- An exported mapping row (and a whitelist row) also carries `sourceDataType`, the type the entity stores for its source column, next to `type`, which is the target column's. A restore builds the source columns from live discovery, and a source with no schema (ArangoDB, CouchDB, MongoDB, Neo4j) infers the type of a column from a sample of its data, so after the data changed discovery could report another one (`number` re-inferred as `integer` reads a later 1.5 as null); a column retyped by hand (to `json`, say) lost its type on every restore, SQL sources included. A restore gives the source column the `sourceDataType` of its row, for a key too, and logs at INFO the column with both types when it differs from discovery. A type the source agent's `dataTypesMatrix` does not know is logged as a warning naming the table and the column, and the column keeps the type discovery reports. A row without `sourceDataType` (an older backup), or with a null one, restores from discovery as before. A row of several sources (N:1) carries no per-source metadata, so its columns keep the discovered type.
- Column names that differ by case only are different columns: a Cosmos DB container holds its system key `id` next to a document field `ID`, and the export lists both (as `keys` and as two rows). A name in `keys`, `columns` or `targetKeys` is the column spelt exactly so, and only a name no column is spelt as falls back to the one column that spells it case-insensitively (a SQL source or target may fold case); a name that several columns spell so is refused as unknown. The target columns the YAML names that differ by case only count as two even where the target does not hold both yet.
- The export of a table with an unlocked schema writes `targetOnlyColumns` for every target column no source column feeds (the columns a UDF writes, and those a field function produces), as objects with `name`, `type`, `dataLength`, `numericPrecision`, `numericScale`, `isNullable` and `position`, next to `unlockedSchema: true`. The restore adds them to the target columns with that type, nullability and position (0 when an entry declares none). The target table is created from `targetOnlyColumns` alone only when the YAML has no `source` rows.

## Support

For support and bug reports, please create an issue in the GitLab repository.

## Contributing

How code is written, tested, reviewed and released here (conventions, coding and review rules, the CI gates, the
merge request, the release tags and their release notes) is in [`AGENTS.md`](AGENTS.md).

## DBMoto Metadata Conversion

### Overview
The included `parse_dbmoto_metadata_xml.py` script converts DbMoto metadata XML files into YAML configurations compatible with the Gluesync bootstrapper. It extracts database schemas, tables, and fields from the XML and generates structured YAML files.

### Requirements

- Python 3.9+
- pip3 package manager

## Gluesync Automator (desktop executable)

Gluesync Automator is a lightweight web-based wrapper that simplifies running `create_all_entities.py` without needing to install Python dependencies manually.

### Features

- Cross-platform desktop executable generated via PyInstaller
- Embedded FastAPI server served on `http://localhost:8080`
- Minimal UI to:
  - Authenticate to CoreHub (username/password, TLS toggle, skip verification)
  - Upload YAML configuration files
  - Toggle script options (skip errors, create tables, scheduling)
  - Stream execution logs in real time

### Local development

```bash
pip3 install --break-system-packages -r requirements.txt
python3 run_automator.py --open-browser
```

This launches the UI and opens the browser automatically. The default port is 8080.

### Building executables manually

```bash
pip3 install --break-system-packages pyinstaller
pyinstaller automator.spec --clean --distpath .automator-build/dist --workpath .automator-build/build
```

Outputs will be located under `.automator-build/dist/gluesync-automator/`.

#### macOS-specific build

For a native macOS executable (including VERSION support derived from the latest `automator-*` git tag), run from the repository root:

```bash
pyinstaller automator-macos.spec --clean --distpath .automator-build/dist --workpath .automator-build/build
```

The resulting binary will be available at:

- `.automator-build/dist/gluesync-automator-macos`

### GitLab CI automation

Pushing a tag named `automator-<version>` (for example, `automator-1.4.36`) builds `gluesync-automator-linux`
(`automator-linux.spec`) and `gluesync-automator-windows.exe` (`automator-windows.spec`), signs and smoke-tests the
Windows exe, publishes both to the molo17.com downloads and updates the Automator version in the agent catalog. The jobs
and the release steps are described in [`AGENTS.md`](AGENTS.md) ("Quality gates", "Releases").

### Usage

The DbMoto XML converter supports two usage modes:

### 1. Command Line Interface (CLI)

Run the script directly on your local machine:

#### Basic Usage

```bash
python3 parse_dbmoto_metadata_xml.py /path/to/your/dbmoto_export.xml
```

#### Advanced Usage

```bash
python3 parse_dbmoto_metadata_xml.py /path/to/your/dbmoto_export.xml \
  --output-dir ./output_configs \
  --template ./custom-template.yaml \
  --include-targets \
  --force-schemas "SOURCE_SCHEMA:TARGET_SCHEMA"
```

#### Arguments

- `xml_path` (required): Path to the DbMoto metadata XML file
- `--output-dir`: Directory to save generated YAML files (default: `schemas_yaml`)
- `--template`: Path to template YAML file (optional)
- `--include-targets`: Process target connections (default: `true`)
- `--no-include-targets`: Disable target connection processing
- `--force-schemas`: Override schema mappings

#### Output

- YAML configuration files in the output directory
- `conversion_report.txt` with processing details
- Console output with progress information

### 2. AWS Lambda API

Deploy as a serverless API for programmatic access:

### Notes

- The script automatically handles different naming conventions in the XML
- Missing names will be automatically generated (e.g., `Schema_123`, `Table_456`)
- Field types are converted to lowercase for consistency

### Troubleshooting

- Ensure the XML file is a valid DbMoto metadata export
- Check file permissions for both input and output directories
- Verify that the template file (if specified) is a valid YAML file
- Consult the [DbMoto XML Hierarchy Documentation](dbmoto-converter/dbmoto_xml_hierarchy.md) for understanding the XML structure

### Quick Deploy

1. **Prerequisites:**
   - AWS CLI configured with appropriate permissions
   - Python 3.9+ installed locally

2. **Deploy to AWS:**
   ```bash
   # Navigate to the API directory
   cd dbmoto-converter

   # Deploy to AWS (requires AWS CLI configured)
   ./deploy.sh
   ```

3. **Get the API endpoint:**
   The deployment script will output the API endpoint URL and S3 bucket name.

### GitLab CI/CD

The repository has two separate deployment pipelines:

#### **1. DbMoto Converter (Lambda)**

Triggered by tags matching `dbmoto-*` (e.g., `dbmoto-1.0.0`, `dbmoto-v2.1.3`)

```bash
# Deploy the Lambda API
git tag dbmoto-1.0.0
git push origin dbmoto-1.0.0
```

This triggers:

1. **Lambda function** deployment to AWS (`deploy_lambda`)
2. **Azure mirror** deployment (`deploy:azure`, see [`dbmoto-converter/azure/README.md`](dbmoto-converter/azure/README.md))

The release steps, including the release notes, are in [`AGENTS.md`](AGENTS.md) ("Releases").

The converter page is part of the MOLO17 website (molo17-com repository, `/syniti-replicate-metadata-converter/`), which calls the Lambda API at `https://dbmoto-converter.labs.molo17.com/convert`: a converter release needs no website change unless the API changes.

#### **2. Bootstrapper Docker Image**

Triggered by tags matching `tag-*` (e.g., `tag-1.0.0`, `tag-v2.1.3`)

```bash
# Deploy Docker image
git tag tag-1.0.0
git push origin tag-1.0.0
```

The same tags also build the Windows container image (`<version>-win-nanoserver-ltsc2022` and `ltsc2019`, see "Windows container image") on the Windows runners and push it to Nexus.

#### Required GitLab CI/CD Variables

```
AWS_ACCESS_KEY_ID=your_aws_access_key_id
AWS_SECRET_ACCESS_KEY=your_aws_secret_access_key
FTP_USER=your_ftp_username
FTP_PASSWORD=your_ftp_password
FTP_SITE=c1107198.sgvps.net
```

### API examples

#### Python Example

```python
import requests
import zipfile
import io

# Convert XML file
response = requests.post(
    'https://your-endpoint.execute-api.region.amazonaws.com/prod/convert',
    files={'xml_file': open('metadata.xml', 'rb')},
    data={'include_targets': 'true'}
)

result = response.json()
print(f"Generated {result['stats']['yaml_files_generated']} YAML files")

# Download and extract the zip file
zip_response = requests.get(result['stats']['zip_file_url'])
zip_file = zipfile.ZipFile(io.BytesIO(zip_response.content))
zip_file.extractall('conversion_outputs')
print("Files extracted to: conversion_outputs/")
```

#### Advanced Usage

```python
# With custom template and forced schema mappings
response = requests.post(
    'https://your-api-endpoint.execute-api.region.amazonaws.com/prod/convert',
    files={
        'xml_file': open('metadata.xml', 'rb'),
        'template_file': open('custom-template.yaml', 'rb')  # Optional
    },
    data={
        'include_targets': 'true',
        'force_schemas': 'SOURCE_SCHEMA:TARGET_SCHEMA'  # Optional
    }
)
```

### API Response Format

```json
{
  "status": "success",
  "message": "Successfully processed 3 YAML files",
  "request_id": "12345678-1234-1234-1234-123456789012",
  "results": {
    "zip_file": {
      "name": "conversion_outputs_12345678-1234-1234-1234-123456789012.zip",
      "url": "https://s3-url/conversion_outputs_12345678-1234-1234-1234-123456789012.zip",
      "size": 15360
    }
  },
  "stats": {
    "yaml_files_generated": 3,
    "tables_processed": 15,
    "zip_file_url": "https://s3-url/conversion_outputs_12345678-1234-1234-1234-123456789012.zip",
    "zip_file_size": 15360
  }
}
```

### Download Results

The API returns a single zip file containing all generated files:

```bash
# Download the zip file
curl -o conversion_outputs.zip "$ZIP_FILE_URL"

# Extract contents
unzip conversion_outputs.zip
```

### Parameters

- `xml_file` (required): DbMoto XML metadata file
- `template_file` (optional): Custom YAML template file
- `include_targets` (optional): Process target connections (default: `true`)
- `force_schemas` (optional): Override schema mappings (format: `SOURCE:TARGET,SOURCE2:TARGET2`)

### Files and Limits

- **XML file size**: Up to 10MB (API Gateway limit)
- **Processing timeout**: 15 minutes
- **Result URLs**: Valid for 1 hour
- **Output storage**: S3 bucket (automatically created)

### Cost Estimation

- **Lambda**: ~$0.0000002 per request + $0.00001667 per GB-second
- **API Gateway**: ~$3.50 per million requests
- **S3**: ~$0.023 per GB stored + $0.0004 per 1,000 requests
- **Example**: 100 conversions/month ≈ $0.50

### Manual Deployment

If you prefer manual deployment:

```bash
# 1. Navigate to the API directory
cd dbmoto-converter

# 2. Package the Lambda function
pip install -r requirements.txt -t lambda-package/
cp ../parse_dbmoto_metadata_xml.py lambda-package/
cp ../table-list-template-basic.yaml lambda-package/
cd lambda-package && zip -r ../lambda-package.zip .

# 3. Deploy CloudFormation
aws cloudformation create-stack \
  --stack-name dbmoto-xml-converter \
  --template-body file://cloudformation-template.yaml \
  --capabilities CAPABILITY_IAM
```

### Cleanup

To remove the deployment:
```bash
aws cloudformation delete-stack --stack-name dbmoto-xml-converter
```

### Security Considerations

- **Authentication**: Add API Gateway authorizers for production use
- **CORS**: Configure for web applications
- **File validation**: XML content is validated during processing
- **Rate limiting**: Configure API Gateway throttling

## MCP Server (AI Agent Integration)

Gluesync exposes a **Model Context Protocol (MCP) server** that lets any MCP-compatible AI agent (Claude Desktop, Cursor, OpenClaw, custom agents) control CoreHub pipeline operations directly — no manual API calls needed.

### What agents can do

| Tool | Description |
|---|---|
| `list_pipelines` | List all pipelines |
| `get_pipeline` | Full config and agent details |
| `get_pipeline_status` | Health summary (syncing / idle / erroring / paused) |
| `start_entity_sync` | Start sync, optionally with snapshot |
| `stop_entity_sync` | Stop sync for one or all entities |
| `export_pipeline_yaml` | Export pipeline config to YAML |
| `get_notifications` | Recent CoreHub events and errors |
| *(and more…)* | See [`mcp_server/README.md`](mcp_server/README.md) for the full list |

### Quick start — SSE (Automator running)

If the Automator is already running, the MCP server is available immediately:

```
http://localhost:<AUTOMATOR_PORT>/mcp/sse
```

Point your MCP client at that URL. No extra setup required.

### Quick start — stdio (Claude Desktop / CLI)

```json
{
  "mcpServers": {
    "gluesync": {
      "command": "python3",
      "args": ["-m", "mcp_server.server"],
      "cwd": "/path/to/gluesync-bootstrapper",
      "env": {
        "COREHUB_TOKEN": "your-token",
        "CORE_HUB_URL": "https://localhost:1717"
      }
    }
  }
}
```

### Authentication

Pass a CoreHub JWT as the `token` argument to any tool call, or set `COREHUB_TOKEN` in the environment once and omit it from every call.

→ Full documentation, example agent interactions, and all available tools: [`mcp_server/README.md`](mcp_server/README.md)
