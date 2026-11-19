import { initCustomImport, getCustomImportPasswords } from './custom_import.js';
import { initEntityImport } from './entity_import.js';
import { initGs1Import } from './gs1_import.js';
import { createLogPanel } from './log_panel.js';

// What an export could not do with its secrets (masked instead of sealed, the public default key): a JSON list the
// Automator sends in this header next to the download (the archive lists them too).
const EXPORT_WARNINGS_HEADER = 'X-Gluesync-Export-Warnings';

function exportWarnings(response) {
  try {
    const warnings = JSON.parse(response.headers.get(EXPORT_WARNINGS_HEADER) || '[]');
    return Array.isArray(warnings) ? warnings.map(String) : [];
  } catch (err) {
    console.warn('Unreadable export warnings header', err);
    return [];
  }
}

/**
 * The storage key typed for an export ('' without "Include secrets" or without a key). It decides alone the key that
 * seals the export, and Core Hub is not asked: a key mistyped in its hidden field would seal secrets that open
 * nowhere, so it is typed twice and an export whose two entries differ is refused (Error).
 */
function typedExportKey(includeSecrets, key, confirmation) {
  if (!includeSecrets || (!key && !confirmation)) return '';
  if (key !== confirmation) {
    throw new Error('The two storage keys typed differ: type the same key in both fields, or leave both empty');
  }
  return key;
}

/**
 * Download an export by POST: the options travel in the body, and so does the storage key, never in a URL
 * (proxies and logs keep URLs). The key is sent only with "Include secrets", and the page does not keep it.
 */
async function postExport(url, { includeSecrets = false, storageKey = '' } = {}, fallbackFilename, failure) {
  const response = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      include_secrets: includeSecrets,
      storage_key: includeSecrets && storageKey ? storageKey : null,
    }),
  });
  if (!response.ok) {
    const detail = await response.json().catch(() => ({}));
    const reason = typeof detail.detail === 'string' ? detail.detail : '';
    throw new Error(reason || `${failure}: ${response.status} ${response.statusText}`);
  }
  const blob = await response.blob();
  const filename = response.headers.get('Content-Disposition')?.split('filename=')[1]?.replace(/"/g, '') || fallbackFilename;
  return { blob, filename, warnings: exportWarnings(response) };
}

const api = {
  async getState() {
    const res = await fetch('/api/state');
    if (!res.ok) throw new Error(`State request failed: ${res.status}`);
    return res.json();
  },
  async getCorehubOverview() {
    const res = await fetch('/api/corehub/overview');
    if (res.status === 401) return null;
    if (!res.ok) {
      const detail = await res.json().catch(() => ({}));
      throw new Error(detail.detail || 'Failed to load CoreHub overview');
    }
    return res.json();
  },
  async exportPipelineFull(pipelineId, options = {}) {
    return postExport(`/api/export/pipeline/${encodeURIComponent(pipelineId)}/full`, options,
      `pipeline_${pipelineId}_backup.zip`, 'Full backup export failed');
  },
  async login(payload) {
    const res = await fetch('/api/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({}));
      throw new Error(detail.detail || 'Authentication failed');
    }
    return res.json();
  },
  async logout() {
    const res = await fetch('/api/logout', { method: 'POST' });
    if (!res.ok) throw new Error('Logout failed');
    return res.json();
  },
  async uploadYaml(file) {
    const form = new FormData();
    form.append('file', file);
    const res = await fetch('/api/upload', {
      method: 'POST',
      body: form,
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({}));
      throw new Error(detail.detail || 'Upload failed');
    }
    return res.json();
  },
  async startRun(payload) {
    const res = await fetch('/api/run', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({}));
      throw new Error(detail.detail || 'Run start failed');
    }
    return res.json();
  },
  async getCurrentRun(includeLogs = false) {
    const res = await fetch(`/api/run/current${includeLogs ? '?include_logs=true' : ''}`);
    if (!res.ok) throw new Error('Failed to fetch run status');
    return res.json();
  },
  async listPipelines() {
    const res = await fetch('/api/pipelines');
    if (!res.ok) throw new Error('Failed to list pipelines');
    return res.json();
  },
  async bulkListSchemas(pipelineId) {
    const res = await fetch(`/api/bulk/schemas?pipelineId=${encodeURIComponent(pipelineId)}`);
    if (!res.ok) throw new Error('Failed to list source schemas');
    return res.json();
  },
  async bulkListTables(pipelineId, schema) {
    const res = await fetch(`/api/bulk/tables?pipelineId=${encodeURIComponent(pipelineId)}&schema=${encodeURIComponent(schema)}`);
    if (!res.ok) throw new Error('Failed to list source tables');
    return res.json();
  },
  async bulkCreate(payload) {
    const res = await fetch('/api/bulk/create', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({}));
      throw new Error(detail.detail || 'Bulk entity creation failed');
    }
    return res.json();
  },
  async bulkTemplate(payload) {
    const res = await fetch('/api/bulk/template', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({}));
      throw new Error(detail.detail || 'Bulk template export failed');
    }
    const blob = await res.blob();
    const filename = res.headers.get('Content-Disposition')?.split('filename=')[1]?.replace(/"/g, '')
      || 'template.yaml';
    return { blob, filename };
  },
  async exportPipeline(pipelineId, options = {}) {
    return postExport(`/api/export/pipeline/${encodeURIComponent(pipelineId)}`, options, 'backup.yaml',
      'Export failed');
  },
  async exportAllPipelines(options = {}) {
    return postExport('/api/export/all-pipelines', options, 'pipeline_backups.zip', 'Export all failed');
  },
  async exportAiSettings(includeSecrets, passphrase, currentPassword) {
    const response = await fetch('/api/export/ai-settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        include_secrets: includeSecrets,
        passphrase: includeSecrets ? passphrase : null,
        current_password: includeSecrets ? currentPassword : null,
      }),
    });
    if (!response.ok) {
      const detail = await response.json().catch(() => ({}));
      throw new Error(detail.detail || `AI settings export failed: ${response.status}`);
    }
    const blob = await response.blob();
    const filename = response.headers.get('Content-Disposition')?.split('filename=')[1]?.replaceAll('"', '') || 'ai_settings.json';
    return { blob, filename };
  },
  async importAiSettings(file, passphrase, dryRun) {
    const form = new FormData();
    form.append('file', file);
    if (passphrase) {
      form.append('passphrase', passphrase);
    }
    form.append('dry_run', dryRun ? 'true' : 'false');
    const res = await fetch('/api/import/ai-settings', { method: 'POST', body: form });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({}));
      throw new Error(detail.detail || `AI settings import failed: ${res.status}`);
    }
    return res.json();
  },
  async importConfig(file) {
    const form = new FormData();
    form.append('file', file);
    const res = await fetch('/api/import/config', {
      method: 'POST',
      body: form,
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({}));
      throw new Error(detail.detail || 'Config import failed');
    }
    return res.json();
  },
  async importAll(file, autoDeployAgents = true, agentPasswords = null, storageKey = '') {
    const form = new FormData();
    form.append('file', file);
    if (agentPasswords && Object.keys(agentPasswords).length) {
      form.append('agent_passwords', JSON.stringify(agentPasswords));
    }
    // In the body only, for this import only: it opens the sealed secrets of the backup.
    if (storageKey) {
      form.append('storageKey', storageKey);
    }
    const res = await fetch('/api/import/all', {
      method: 'POST',
      body: form,
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({}));
      throw new Error(detail.detail || 'Import all failed');
    }
    return res.json();
  },
  async validateAll(file, storageKey = '') {
    const form = new FormData();
    form.append('file', file);
    if (storageKey) {
      form.append('storageKey', storageKey);
    }
    const res = await fetch('/api/import/validate-all', {
      method: 'POST',
      body: form,
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({}));
      throw new Error(detail.detail || 'Validation failed');
    }
    return res.json();
  },
  async duplicatePipeline(payload, options = {}) {
    const { signal } = options;
    const requestInit = {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    };
    if (signal) {
      requestInit.signal = signal;
    }
    const res = await fetch(`/api/duplicate/pipeline/${encodeURIComponent(payload.pipelineId)}`, requestInit);
    if (!res.ok) {
      const detail = await res.json().catch(() => ({}));
      throw new Error(detail.detail || 'Pipeline duplication failed');
    }
    return res.json();
  },
  async cancelDuplicate() {
    const res = await fetch('/api/duplicate/cancel', { method: 'POST' });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(body.detail || body.message || 'Duplicate cancellation failed');
    }
    return body;
  },
};

const ui = (() => {
  const statusEl = document.getElementById('status-indicator');
  const authMessageEl = document.getElementById('auth-message');
  const configMessageEl = document.getElementById('config-message');
  const exportMessageEl = document.getElementById('export-message');
  const bulkMessageEl = document.getElementById('bulk-message');
  const duplicateMessageEl = document.getElementById('duplicate-message');
  const logoutBtn = document.getElementById('logout-btn');
  const runBtn = document.getElementById('run-btn');
  const exportBtn = document.getElementById('export-btn');
  const exportPipelineFullBtn = document.getElementById('export-pipeline-full-btn');
  const exportAllBtn = document.getElementById('export-all-btn');
  const validateAllBtn = document.getElementById('validate-all-btn');
  const importConfigBtn = document.getElementById('import-config-btn');
  const importAllBtn = document.getElementById('import-all-btn');
  const logOutput = document.getElementById('log-output');
  const logTemplate = document.getElementById('log-line-template');
  const footerYear = document.getElementById('footer-year');
  const versionLabel = document.getElementById('version-label');
  const corehubUrlInput = document.getElementById('corehub-url');
  const usernameInput = document.getElementById('username');
  const passwordInput = document.getElementById('password');

  footerYear.textContent = new Date().getFullYear();

  // Hide actions that depend on user-provided files until those files are present
  if (runBtn) {
    runBtn.style.display = 'none';
  }
  if (importConfigBtn) {
    importConfigBtn.style.display = 'none';
  }
  if (importAllBtn) {
    importAllBtn.style.display = 'none';
  }
  if (validateAllBtn) {
    validateAllBtn.style.display = 'none';
  }

  function setStatus(status, text) {
    statusEl.textContent = text;
    statusEl.className = `status status-${status}`;
  }

  function renderRunEntitySummary(summary, { onRetry } = {}) {
    const host = document.getElementById('run-entity-summary');
    if (!host) return;
    host.replaceChildren();
    if (!summary || (summary.ok == null && summary.failed == null)) {
      host.hidden = true;
      return;
    }
    const ok = Number(summary.ok || 0);
    const failed = Number(summary.failed || 0);
    const skipped = Number(summary.skipped || 0);
    const h = document.createElement('h4');
    if (summary.partial) {
      h.textContent = 'Partial import — successes are kept';
    } else if (failed) {
      h.textContent = 'Import finished with failures';
    } else {
      h.textContent = 'Import summary';
    }
    const counts = document.createElement('p');
    counts.className = 'run-entity-counts';
    counts.textContent = `OK ${ok} · failed ${failed} · skipped ${skipped}`;
    host.append(h, counts);
    const failures = summary.failures || [];
    if (failures.length) {
      const ul = document.createElement('ul');
      failures.slice(0, 50).forEach((f) => {
        const li = document.createElement('li');
        const name = document.createElement('span');
        name.className = 'mono';
        name.textContent = f.entity || '(unknown)';
        li.append(name, document.createTextNode(` — ${f.reason || ''}`));
        ul.appendChild(li);
      });
      host.appendChild(ul);
    }
    const skippedEntities = summary.skippedEntities || [];
    if (skippedEntities.length) {
      const p = document.createElement('p');
      p.className = 'hint-text';
      p.textContent = `Skipped (already in pipeline): ${skippedEntities.join(', ')}`;
      host.appendChild(p);
    }
    const ids = summary.failedEntityIds || [];
    if (ids.length && typeof onRetry === 'function') {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'secondary';
      btn.id = 'retry-failed-entities-btn';
      btn.textContent = `Retry failed (${ids.length})`;
      btn.title = 'Re-run only the failed entities with onExisting=skip (idempotent).';
      btn.addEventListener('click', () => onRetry(ids));
      host.appendChild(btn);
    }
    host.hidden = false;
  }

  function setAuthMessage(message, type = '') {
    authMessageEl.textContent = message;
    authMessageEl.className = `message ${type}`;
  }

  function setConfigMessage(message, type = '') {
    configMessageEl.textContent = message;
    configMessageEl.className = `message ${type}`;
  }

  function setExportMessage(message, type = '') {
    if (!exportMessageEl) return;
    exportMessageEl.textContent = message;
    exportMessageEl.className = `message ${type}`;
  }

  function setBulkMessage(message, type = '') {
    if (!bulkMessageEl) return;
    bulkMessageEl.textContent = message;
    bulkMessageEl.className = `message ${type}`;
  }

  function setDuplicateMessage(message, type = '') {
    if (!duplicateMessageEl) return;
    duplicateMessageEl.textContent = message;
    duplicateMessageEl.className = `message ${type}`;
  }

  function setVersionLabel(message) {
    if (!versionLabel) return;
    versionLabel.textContent = message;
  }

  function formatAddress(url) {
    if (!url) return '';
    try {
      const parsed = new URL(url);
      return parsed.host + parsed.pathname.replace(/\/$/, '');
    } catch (err) {
      return url.replace(/^[a-zA-Z]+:\/\//, '');
    }
  }

  function setConnectionInfo(corehubUrl, pipelineCount) {
    const connectionInfoEl = document.getElementById('connection-info');
    const corehubInstanceEl = document.getElementById('corehub-instance');
    const pipelineCountEl = document.getElementById('pipeline-count');
    
    if (connectionInfoEl && corehubInstanceEl && pipelineCountEl) {
      if (corehubUrl && pipelineCount !== undefined) {
        const displayAddress = formatAddress(corehubUrl);
        corehubInstanceEl.textContent = `Connected to: ${displayAddress}`;
        pipelineCountEl.textContent = `${pipelineCount} pipelines`;
        connectionInfoEl.style.display = '';
      } else {
        connectionInfoEl.style.display = 'none';
      }
    }
  }

  function setAuthFieldsLocked(locked) {
    if (corehubUrlInput) corehubUrlInput.disabled = locked;
    if (usernameInput) usernameInput.disabled = locked;
    if (passwordInput) passwordInput.disabled = locked;
  }

  function setAuthEnabled(enabled) {
    logoutBtn.disabled = !enabled;
    document.querySelector('#login-form button[type="submit"]').disabled = enabled;
    runBtn.disabled = !enabled;
    if (exportBtn) {
      exportBtn.disabled = !enabled;
    }
    if (exportPipelineFullBtn) {
      exportPipelineFullBtn.disabled = !enabled;
    }
    if (exportAllBtn) {
      exportAllBtn.disabled = !enabled;
    }
    if (validateAllBtn) {
      validateAllBtn.disabled = !enabled;
    }
    if (importConfigBtn) {
      importConfigBtn.disabled = !enabled;
    }
    if (importAllBtn) {
      importAllBtn.disabled = !enabled;
    }
    const duplicateBtn = document.getElementById('duplicate-btn');
    if (duplicateBtn) {
      duplicateBtn.disabled = !enabled;
    }
    const duplicateSelect = document.getElementById('duplicate-pipeline-id');
    if (duplicateSelect) {
      duplicateSelect.disabled = !enabled;
    }
  }

  const logPanel = createLogPanel({
    logOutput,
    logTemplate,
    logFollowEl: document.getElementById('log-follow'),
    logLevelEl: document.getElementById('log-level-filter'),
    logSearchEl: document.getElementById('log-search'),
    logCopyBtn: document.getElementById('log-copy-btn'),
    logDownloadBtn: document.getElementById('log-download-btn'),
    logSummaryEl: document.getElementById('log-summary'),
    logHintsEl: document.getElementById('log-hints'),
    logHistoryEl: document.getElementById('log-history'),
    logCollapseBtn: document.getElementById('log-collapse-btn'),
    logCardEl: document.getElementById('log-card'),
  });
  const renderLogs = (...args) => logPanel.renderLogs(...args);
  const appendLogLine = (...args) => logPanel.appendLogLine(...args);
  const syncServerLogs = (...args) => logPanel.syncServerLogs(...args);
  const clearLogPanel = (...args) => logPanel.clearLogPanel(...args);
  const formatLogTs = logPanel.formatLogTs;

  return {
    setStatus,
    renderRunEntitySummary,
    setAuthMessage,
    setConfigMessage,
    setExportMessage,
    setBulkMessage,
    setDuplicateMessage,
    setAuthEnabled,
    renderLogs,
    appendLogLine,
    syncServerLogs,
    clearLogPanel,
    formatLogTs,
    lockAuthFields: setAuthFieldsLocked,
    setVersion: setVersionLabel,
    setConnectionInfo,
    runBtn,
    logoutBtn,
    exportAllBtn,
    exportPipelineFullBtn,
  };
})();

const corehubUI = (() => {
  const summaryEl = document.getElementById('corehub-summary-message');
  const baseUrlEl = document.getElementById('corehub-base-url');
  const tlsEl = document.getElementById('corehub-ssl');
  const verifyEl = document.getElementById('corehub-verify');
  const chronosStatusEl = document.getElementById('corehub-chronos-status');
  const pipelineTotalEl = document.getElementById('corehub-pipeline-count');
  const agentTotalEl = document.getElementById('corehub-agent-count');
  const entityTotalEl = document.getElementById('corehub-entity-count');
  const scheduleTotalEl = document.getElementById('corehub-schedule-count');
  const runningContainerTotalEl = document.getElementById('corehub-running-container-count');
  const pipelinesListEl = document.getElementById('corehub-pipelines-list');
  const envMetricsEl = document.getElementById('corehub-environment-metrics');
  const totalsMetricsEl = document.getElementById('corehub-total-metrics');

  if (!summaryEl || !pipelinesListEl) {
    return {
      updateEnvironment: () => {},
      showLoading: () => {},
      showSignedOut: () => {},
      showError: () => {},
      renderOverview: () => {},
    };
  }

  const setSummary = (message, type = 'info') => {
    summaryEl.textContent = message;
    summaryEl.className = message ? `message ${type}` : 'message';
  };

  const setText = (el, value) => {
    if (el) {
      el.textContent = value;
    }
  };

  const formatToggle = (value, labels = ['Disabled', 'Enabled']) => {
    if (value === null || value === undefined) return '—';
    return value ? labels[1] : labels[0];
  };

  const getChronosJobStats = (service = {}) => {
    const enabled = Number.isFinite(service.enabledJobs) ? service.enabledJobs : 0;
    let total = Number.isFinite(service.totalJobs) ? service.totalJobs : enabled;
    if (total < enabled) {
      total = enabled;
    }
    return { enabled, total };
  };

  const formatChronosStatus = (service = {}) => {
    if (!service.available) return 'Unavailable';
    return 'Available';
  };

  const formatChronosScheduleMetric = (service = {}) => {
    if (!service.available) return 'Unavailable';
    const { enabled, total } = getChronosJobStats(service);
    if (total === 0) return '0 jobs';
    return `${enabled}/${total} jobs enabled`;
  };

  const setMetricsLoading = (isLoading) => {
    [envMetricsEl, totalsMetricsEl].forEach((el) => {
      if (!el) return;
      el.classList.toggle('is-loading', isLoading);
    });
  };

  const renderPipelines = (pipelines = []) => {
    pipelinesListEl.innerHTML = '';
    if (!pipelines.length) {
      const empty = document.createElement('li');
      empty.className = 'corehub-empty';
      empty.textContent = 'No pipelines detected.';
      pipelinesListEl.appendChild(empty);
      return;
    }

    pipelines.forEach((pipeline) => {
      const li = document.createElement('li');
      li.className = 'corehub-pipeline';

      const header = document.createElement('div');
      header.className = 'corehub-pipeline-header';

      const title = document.createElement('h4');
      const pipelineId = pipeline.pipelineId || pipeline.id || pipeline.pipeline_id || '';
      const pipelineName = pipeline.name || pipelineId || 'Unnamed pipeline';
      title.textContent = pipelineId ? `${pipelineName} (${pipelineId})` : pipelineName;
      header.appendChild(title);

      const counts = document.createElement('span');
      counts.className = 'corehub-pipeline-meta';
      counts.textContent = `Agents: ${pipeline.agentCount || 0} · Entities: ${pipeline.entityCount || 0}`;
      header.appendChild(counts);

      li.appendChild(header);

      if (pipeline.description) {
        const desc = document.createElement('p');
        desc.className = 'corehub-pipeline-meta';
        desc.textContent = pipeline.description;
        li.appendChild(desc);
      }

      const agents = Array.isArray(pipeline.agents) ? pipeline.agents : [];
      if (agents.length) {
        const agentRow = document.createElement('div');
        agentRow.className = 'corehub-pipeline-meta';
        agents.forEach((agent) => {
          const pill = document.createElement('span');
          pill.className = 'corehub-agent-pill';
          const tag = agent.tag || 'unknown';
          const type = agent.type || '?';
          pill.textContent = `${type}: ${tag}`;
          agentRow.appendChild(pill);
        });
        li.appendChild(agentRow);
      }

      pipelinesListEl.appendChild(li);
    });
  };

  return {
    updateEnvironment(state) {
      if (!state) {
        return;
      }
      setText(baseUrlEl, state.baseUrl || '—');
      setText(tlsEl, formatToggle(state.useSsl));
      setText(verifyEl, formatToggle(state.skipVerify, ['Enforced', 'Skipped']));
      const services = state.services || {};
      setText(chronosStatusEl, formatChronosStatus(services.chronos));
      const urlText = state.baseUrl || 'unknown Core Hub';
      const tlsText = formatToggle(state.useSsl);
      setSummary(`Connected to ${urlText} · TLS ${tlsText}`, 'success');
    },
    showLoading(message = 'Loading Core Hub data…') {
      if (!document.body.classList.contains('is-authenticated')) return;
      setSummary(message, 'info');
      pipelinesListEl.innerHTML = '';
      setMetricsLoading(true);
    },
    showSignedOut() {
      setSummary('Sign in to load Core Hub environment details.', 'info');
      setText(baseUrlEl, '—');
      setText(tlsEl, '—');
      setText(verifyEl, '—');
      setText(chronosStatusEl, '—');
      setText(pipelineTotalEl, '0');
      setText(agentTotalEl, '0');
      setText(entityTotalEl, '0');
      setText(scheduleTotalEl, '0 jobs');
      setText(runningContainerTotalEl, '0');
      pipelinesListEl.innerHTML = '';
      const empty = document.createElement('li');
      empty.className = 'corehub-empty';
      empty.textContent = 'No data available.';
      pipelinesListEl.appendChild(empty);
      setMetricsLoading(false);
    },
    showError(message) {
      setSummary(message, 'error');
    },
    renderOverview(data) {
      if (!data) {
        this.showError('No overview data returned.');
        return;
      }
      const env = data.environment || {};
      this.updateEnvironment({
        baseUrl: env.baseUrl,
        useSsl: env.useSsl,
        skipVerify: env.skipVerify,
        enableScheduling: env.enableScheduling,
        createTables: env.createTables,
        services: data.services,
      });
      const totals = data.totals || {};
      const services = data.services || {};
      setText(pipelineTotalEl, String(totals.pipelines ?? 0));
      setText(agentTotalEl, String(totals.agents ?? 0));
      setText(entityTotalEl, String(totals.entities ?? 0));
      if (services.chronos) {
        setText(scheduleTotalEl, formatChronosScheduleMetric(services.chronos));
      } else {
        setText(scheduleTotalEl, String(totals.schedules ?? 0));
      }
      setText(runningContainerTotalEl, String(totals.runningContainers ?? 0));
      setSummary('Core Hub statistics updated.', 'success');
      renderPipelines(data.pipelines || []);
      setMetricsLoading(false);
    },
  };
})();

function initTabs() {
  const tabsRoot = document.getElementById('action-tabs');
  if (!tabsRoot) return;

  const tabButtons = Array.from(tabsRoot.querySelectorAll('.tab-button'));
  const tabPanels = Array.from(tabsRoot.querySelectorAll('.tab-panel'));
  const logCard = document.querySelector('.log-card');
  const layout = document.querySelector('.layout');

  const activateTab = (tabName) => {
    if (!tabName) return;
    tabButtons.forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.tab === tabName);
    });
    tabPanels.forEach((panel) => {
      panel.classList.toggle('active', panel.dataset.tabPanel === tabName);
    });
    if (logCard) {
      const shouldHide = tabName === 'corehub' || tabName === 'settings';
      logCard.classList.toggle('is-hidden', shouldHide);
    }
    if (layout) {
      layout.dataset.activeTab = tabName;
    }
  };

  tabButtons.forEach((button) => {
    button.addEventListener('click', () => {
      activateTab(button.dataset.tab);
    });
  });

  const initialTab = tabButtons.find((btn) => btn.classList.contains('active'))?.dataset.tab
    || tabButtons[0]?.dataset.tab;
  activateTab(initialTab);
}

function logActivity(scope, message, level = 'info') {
  if (!message) return;
  ui.appendLogLine(message, { scope: scope || '', level, origin: 'client' });
}

let isRefreshingCorehub = false;

async function refreshCorehubOverview() {
  if (!document.body.classList.contains('is-authenticated')) {
    corehubUI.showSignedOut();
    return;
  }
  if (isRefreshingCorehub) return;
  isRefreshingCorehub = true;
  corehubUI.showLoading();
  try {
    const overview = await api.getCorehubOverview();
    if (!overview) {
      corehubUI.showError('Authentication required to view Core Hub overview.');
      return;
    }
    stateManager.corehubSnapshot = overview;
    corehubUI.renderOverview(overview);
  } catch (err) {
    console.error('Failed to refresh Core Hub overview', err);
    corehubUI.showError(err.message || 'Failed to load Core Hub overview.');
  } finally {
    isRefreshingCorehub = false;
  }
}

const stateManager = {
  yamlFileId: null,
  pollHandle: null,
  lastStatus: 'idle',
  corehubSnapshot: null,
  entityImport: null,
  lastRunSummary: null,

  updateFromState(data) {
    // Toggle global authenticated state for layout/visibility
    document.body.classList.toggle('is-authenticated', !!data.tokenPresent);
    const authCard = document.getElementById('auth-card');
    if (authCard) {
      authCard.classList.toggle('auth-card--collapsed', !!data.tokenPresent);
    }

    document.getElementById('corehub-url').value = data.baseUrl || '';
    document.getElementById('use-ssl').checked = !!data.useSsl;
    document.getElementById('skip-verify').checked = !!data.skipVerify;
    document.getElementById('enable-scheduling').checked = data.enableScheduling;
    document.getElementById('create-tables').checked = data.createTables;

    if (data.corehubOverview) {
      this.corehubSnapshot = data.corehubOverview;
      corehubUI.renderOverview(data.corehubOverview);
    } else if (this.corehubSnapshot) {
      corehubUI.renderOverview(this.corehubSnapshot);
    } else if (data.tokenPresent) {
      corehubUI.showLoading('Waiting for Core Hub overview…');
    }

    ui.setAuthEnabled(data.tokenPresent);
    if (!data.tokenPresent) {
      ui.setStatus('idle', 'Not authenticated');
      ui.renderLogs();
      this.setYamlFile(null);
      corehubUI.showSignedOut();
      return;
    }

    const run = data.run;
    if (run) {
      this.lastStatus = run.status;
      ui.setStatus(run.status, run.status.toUpperCase());
    } else {
      ui.setStatus('ready', 'Ready');
    }
  },

  setYamlFile(fileId) {
    this.yamlFileId = fileId;
     if (ui.runBtn) {
       ui.runBtn.style.display = fileId ? '' : 'none';
     }
  },

  startPolling() {
    this.stopPolling();
    this.pollHandle = setInterval(async () => {
      try {
        const response = await api.getCurrentRun(true);
        if (!response || !response.id) return;
        this.handleRunUpdate(response);
      } catch (err) {
        console.error(err);
      }
    }, 2000);
  },

  stopPolling() {
    if (this.pollHandle) {
      clearInterval(this.pollHandle);
      this.pollHandle = null;
    }
  },

  handleRunUpdate(run) {
    if (!run) return;
    ui.syncServerLogs(run);
    const statusLabel = run.status === 'partial' ? 'PARTIAL' : String(run.status || '').toUpperCase();
    ui.setStatus(run.status, statusLabel);
    this.lastStatus = run.status;
    if (run.corehubOverview) {
      this.corehubSnapshot = run.corehubOverview;
      corehubUI.renderOverview(run.corehubOverview);
    } else if (this.corehubSnapshot) {
      corehubUI.renderOverview(this.corehubSnapshot);
    }
    if (run.status !== 'running') {
      this.stopPolling();
      ui.setAuthEnabled(true);
      this.lastRunSummary = run.summary || null;
      ui.renderRunEntitySummary(run.summary, {
        onRetry: (ids) => this.retryFailedEntities(ids),
      });
      if (run.summary) {
        const s = run.summary;
        logActivity(
          'Config',
          `Entity import summary: OK ${s.ok || 0}, failed ${s.failed || 0}, skipped ${s.skipped || 0}`
            + (run.status === 'partial' ? ' (partial — successes kept)' : ''),
        );
      }
    }
  },

  retryFailedEntities(failedEntityIds) {
    const ids = failedEntityIds || this.lastRunSummary?.failedEntityIds || [];
    if (!ids.length) {
      ui.setConfigMessage('No failed entities to retry', 'error');
      return;
    }
    const skipEl = document.getElementById('skip-errors');
    if (skipEl) skipEl.checked = true;
    const prepared = this.entityImport?.prepareRetryFailed?.(ids);
    if (!prepared) {
      ui.setConfigMessage('Could not prepare retry (open Customize entity creation)', 'error');
      return;
    }
    ui.setConfigMessage(
      `Retrying ${ids.length} failed entit${ids.length === 1 ? 'y' : 'ies'} with onExisting=skip…`,
      'success',
    );
    logActivity('Config', `Retry failed entities: ${ids.join(', ')}`);
    const runBtn = document.getElementById('run-btn');
    if (runBtn && !runBtn.disabled) {
      runBtn.click();
    } else {
      ui.setConfigMessage('Ready to retry — press Start when the form is ready', 'success');
    }
  },
};

async function initialize() {
  try {
    const snapshot = await api.getState();
    stateManager.updateFromState(snapshot);
    if (snapshot.tokenPresent) {
      ui.lockAuthFields(true);
      await Promise.all([
        loadPipelines(),
        refreshCorehubOverview(),
      ]);
    } else {
      ui.lockAuthFields(false);
      corehubUI.showSignedOut();
    }
    await checkAutomatorVersion();
  } catch (err) {
    console.error(err);
    ui.setStatus('failed', 'API unavailable');
  }
}

function parseVersion(value) {
  if (!value) return [0, 0, 0];
  const match = String(value).match(/\d+(?:\.\d+)*/);
  const core = match ? match[0] : '0.0.0';
  return core.split('.').map((part) => {
    const n = parseInt(part, 10);
    return Number.isNaN(n) ? 0 : n;
  });
}

function isNewerVersion(remote, local) {
  const r = parseVersion(remote);
  const l = parseVersion(local);
  const length = Math.max(r.length, l.length);
  for (let i = 0; i < length; i += 1) {
    const rv = r[i] ?? 0;
    const lv = l[i] ?? 0;
    if (rv > lv) return true;
    if (rv < lv) return false;
  }
  return false;
}

async function checkAutomatorVersion() {
  let currentVersion = '0.0.0';

  try {
    const res = await fetch('/api/version');
    if (!res.ok) {
      throw new Error(`Failed to get local version: ${res.status}`);
    }
    const data = await res.json();
    currentVersion = data.version || currentVersion;
    ui.setVersion(`v${currentVersion}`);
  } catch (err) {
    console.error('Failed to determine local Automator version', err);
    ui.setVersion('Automator version: unknown');
    return;
  }

  try {
    const res = await fetch('https://api.backoffice.molo17.com/agent/automator/version');
    if (!res.ok) {
      throw new Error(`Version check failed: ${res.status}`);
    }
    const data = await res.json();
    const latestGa = data.latestVersionGA || data.latestVersionGa || data.latestversionGA;
    if (!latestGa) {
      return;
    }

    if (!isNewerVersion(latestGa, currentVersion)) {
      return;
    }

    // Highlight the version label and make it clickable when an update is available
    ui.setVersion(`v${latestGa} is available`);

    const versionLabelEl = document.getElementById('version-label');
    const changelogContainer = document.getElementById('version-changelog');

    if (versionLabelEl) {
      versionLabelEl.classList.add('version-label--update');
      versionLabelEl.setAttribute('role', 'button');
      versionLabelEl.setAttribute('tabindex', '0');
      versionLabelEl.title = `New version v${latestGa} available. Click to view changelog and download.`;
    }

    const downloadUrl = 'https://molo17.com/gluesync-automator/';
    const attachDownloadHandlers = () => {
      if (!versionLabelEl) return;
      const openDownload = () => {
        window.open(downloadUrl, '_blank', 'noopener');
      };
      versionLabelEl.addEventListener('click', openDownload);
      versionLabelEl.addEventListener('keypress', (event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          openDownload();
        }
      });
    };

    try {
      const clRes = await fetch(
        `/api/changelog/automator/${encodeURIComponent(latestGa)}`,
      );
      if (clRes.status === 404) {
        attachDownloadHandlers();
        return;
      }
      if (!clRes.ok) {
        attachDownloadHandlers();
        throw new Error(`Changelog fetch failed: ${clRes.status}`);
      }

      // Endpoint returns JSON like:
      // { id, versionNumber, releaseDate, changelog, changelogSummary, module }
      const clJson = await clRes.json().catch(() => null);
      const changelog = clJson && typeof clJson.changelog === 'string' ? clJson.changelog : '';

      if (changelog) {
        console.info(`Automator ${latestGa} changelog:\n${changelog}`);
        const container = changelogContainer || document.getElementById('version-changelog');
        if (container) {
          const titleEl = document.createElement('div');
          titleEl.className = 'version-changelog-title';
          titleEl.textContent = `What's new in v${latestGa}`;

          const bodyEl = document.createElement('div');
          bodyEl.className = 'version-changelog-body';
          bodyEl.textContent = changelog;

          const linkEl = document.createElement('a');
          linkEl.href = downloadUrl;
          linkEl.target = '_blank';
          linkEl.rel = 'noopener';
          linkEl.className = 'version-download-link';
          linkEl.textContent = 'Download latest Automator';

          container.innerHTML = '';
          container.appendChild(titleEl);
          container.appendChild(bodyEl);
          container.appendChild(linkEl);

          // Initially keep it hidden; clicking the version label will toggle visibility
          container.classList.remove('is-visible');

          if (versionLabelEl) {
            let outsideClickHandler = null;

            const positionChangelog = () => {
              const rect = versionLabelEl.getBoundingClientRect();
              // For a fixed-position popover, use viewport coordinates only
              const top = rect.bottom + 8;
              const left = rect.left;
              container.style.top = `${top}px`;
              container.style.left = `${left}px`;
              container.style.right = 'auto';
            };

            const toggleChangelog = () => {
              const willShow = !container.classList.contains('is-visible');
              container.classList.toggle('is-visible');

              if (willShow) {
                positionChangelog();

                outsideClickHandler = (event) => {
                  if (
                    !container.contains(event.target) &&
                    !versionLabelEl.contains(event.target)
                  ) {
                    container.classList.remove('is-visible');
                    document.removeEventListener('click', outsideClickHandler);
                    outsideClickHandler = null;
                  }
                };

                // Delay registering to avoid immediately catching the opening click
                setTimeout(() => {
                  if (outsideClickHandler) {
                    document.addEventListener('click', outsideClickHandler);
                  }
                }, 0);
              } else if (outsideClickHandler) {
                document.removeEventListener('click', outsideClickHandler);
                outsideClickHandler = null;
              }
            };

            versionLabelEl.addEventListener('click', toggleChangelog);
            versionLabelEl.addEventListener('keypress', (event) => {
              if (event.key === 'Enter' || event.key === ' ') {
                event.preventDefault();
                toggleChangelog();
              }
            });
          }
        }
      } else {
        // No changelog content returned, go straight to download URL on click
        attachDownloadHandlers();
      }
    } catch (err) {
      console.error('Failed to fetch Automator changelog', err);
      attachDownloadHandlers();
    }
  } catch (err) {
    console.error('Failed to check for latest Automator version', err);
  }
}


function paraphraseImportError(raw) {
  const text = String(raw || '');
  if (/would store the placeholder as the secret itself/i.test(text)) {
    // Secrets other than the passwords that the backup leaves out, and a Core Hub that cannot be sent its placeholder
    // for them: no field of the page takes them.
    const sealedHint = /not opened/i.test(text)
      ? ' A sealed one opens with the Core Hub storage key the backup was sealed with, entered above.'
      : '';
    return 'This backup leaves out secrets other than the passwords (TLS passwords, connection strings, secrets of '
      + 'the custom credentials or of the specific configuration), and this Core Hub has no metadata export (or could '
      + 'not be asked): it would store a placeholder as the secret itself. Write them into agents-config.yaml, or '
      + 'import into a Core Hub with the metadata export, which keeps the value it has stored for each; a masked '
      + `password is entered with Customize.${sealedHint} The log has the details.`;
  }
  if (/sealed/i.test(text)) {
    return 'This backup has sealed secrets that were not opened. Enter the Core Hub storage key the backup was '
      + 'sealed with (the key typed for its export, else that of the Core Hub that exported it) and try again, or use '
      + 'Customize to enter the SOURCE/TARGET passwords. The log has the details.';
  }
  if (/masked|password|\*{3,}|agent_passwords/i.test(text)) {
    return 'This backup has masked passwords. Use Customize to enter SOURCE/TARGET passwords, then Preview and Import selected.';
  }
  return text;
}

function updateEntityStepper(stepIdx) {
  const root = document.getElementById('entity-stepper');
  if (!root) return;
  root.querySelectorAll('[data-entity-step]').forEach((node) => {
    const n = Number(node.dataset.entityStep);
    node.classList.toggle('is-current', n === stepIdx);
    node.classList.toggle('is-done', n < stepIdx);
  });
}

function updateImportButtonsVisibility() {
  const importConfigInput = document.getElementById('import-config-file');
  const importConfigBtnEl = document.getElementById('import-config-btn');
  const importAllInput = document.getElementById('import-all-file');
  const importAllBtnEl = document.getElementById('import-all-btn');
  const validateAllBtnEl = document.getElementById('validate-all-btn');

  console.log('updateImportButtonsVisibility called');
  console.log('importAllInput:', importAllInput);
  console.log('importAllInput?.files:', importAllInput?.files);
  console.log('validateAllBtnEl:', validateAllBtnEl);
  console.log('importAllBtnEl:', importAllBtnEl);

  // Import config button: visible only when a config file is selected
  if (importConfigBtnEl) {
    const hasConfigFile = !!(importConfigInput && importConfigInput.files && importConfigInput.files[0]);
    importConfigBtnEl.disabled = !hasConfigFile;
  }

  // Validate / Import All buttons: visible only when a ZIP file is selected
  const hasZipFile = !!(importAllInput && importAllInput.files && importAllInput.files[0]);
  console.log('hasZipFile:', hasZipFile);
  console.log('Setting validateAllBtnEl.disabled =', !hasZipFile);
  console.log('Setting importAllBtnEl.disabled =', !hasZipFile);
  
  if (validateAllBtnEl) {
    validateAllBtnEl.disabled = !hasZipFile;
    validateAllBtnEl.style.display = hasZipFile ? '' : 'none';
  }
  if (importAllBtnEl) {
    importAllBtnEl.disabled = !hasZipFile;
    importAllBtnEl.style.display = hasZipFile ? '' : 'none';
  }
}

/**
 * Apply bulk-create API response to the UI. Module-scoped so Sonar S7721 does not flag a nested helper.
 * @param {object|null|undefined} res
 */
function applyBulkCreateResult(res) {
  if (Array.isArray(res?.logs) && res.logs.length) {
    ui.renderLogs(res.logs);
  }
  if (typeof res?.message === 'string') {
    ui.setBulkMessage(res.message, res.success === false ? 'error' : 'success');
    logActivity('Bulk', res.message);
    return;
  }
  ui.setBulkMessage('Bulk entity creation completed', 'success');
  logActivity('Bulk', 'Bulk entity creation completed');
}

/**
 * Cancel an in-flight pipeline duplicate. Module-scoped (Sonar S7721); controller passed in.
 * @param {AbortController} controller
 */
async function cancelInFlightDuplicate(controller) {
  try {
    const response = await api.cancelDuplicate();
    ui.setDuplicateMessage(response.message || 'Cancelling duplicate request…', 'warning');
    logActivity('duplicate', response.message || 'Cancellation requested by user');
  } catch (err) {
    ui.setDuplicateMessage(err.message || 'Failed to request cancellation', 'error');
    logActivity('duplicate', `Failed to request cancellation: ${err.message}`);
  } finally {
    controller?.abort();
  }
}

/**
 * Reload the entity Customize picker. reloadEntities already surfaces errors via setMessage;
 * still attach .catch so floating promises are never unhandled (javascript:S9383).
 */
function refreshEntityImportPicker(entityImport) {
  const pending = entityImport?.reloadEntities?.();
  if (pending && typeof pending.then === 'function') {
    pending.catch((err) => {
      ui.setConfigMessage(err?.message || String(err), 'error');
      logActivity('Config', `Entity reload failed: ${err?.message || err}`);
    });
  }
}

function bindEvents() {
  const loginForm = document.getElementById('login-form');
  const configForm = document.getElementById('config-form');
  const yamlInput = document.getElementById('yaml-file');
  const exportForm = document.getElementById('export-form');
  const exportPipelineSelect = document.getElementById('export-pipeline-id');
  const includeSecretsCheckbox = document.getElementById('include-secrets-checkbox');
  const exportStorageKeyInput = document.getElementById('export-storage-key');
  const exportStorageKeyConfirmInput = document.getElementById('export-storage-key-confirm');
  const importStorageKeyInput = document.getElementById('import-storage-key');
  const bulkForm = document.getElementById('bulk-form');
  const bulkPipelineSelect = document.getElementById('bulk-pipeline-id');
  const bulkSchemaSelect = document.getElementById('bulk-source-schema');
  const bulkTargetSchemaInput = document.getElementById('bulk-target-schema');
  const bulkTablesList = document.getElementById('bulk-tables-list');
  const bulkTablesSummary = document.getElementById('bulk-tables-summary');
  const bulkToggleAllBtn = document.getElementById('bulk-toggle-all-btn');
  const bulkCreateBtn = document.getElementById('bulk-create-btn');
  const bulkLoadSchemasBtn = document.getElementById('bulk-load-schemas-btn');
  const bulkDownloadYamlBtn = document.getElementById('bulk-download-yaml-btn');
  const bulkShowAllBtn = document.getElementById('bulk-show-all-btn');
  const importConfigInput = document.getElementById('import-config-file');
  const importConfigBtnEl = document.getElementById('import-config-btn');
  const importAllInput = document.getElementById('import-all-file');
  const importAllBtnEl = document.getElementById('import-all-btn');
  const validateAllBtnEl = document.getElementById('validate-all-btn');
  const customSchemasCheckbox = document.getElementById('custom-schemas');
  const schemaFields = document.getElementById('schema-fields');
  const typeFields = document.getElementById('type-fields');
  const sourceTypeSelect = document.getElementById('source-type');
  const targetTypeSelect = document.getElementById('target-type');
  const corehubRefreshBtn = document.getElementById('corehub-refresh-btn');

  let entityImport;

  let bulkTablesState = [];
  let bulkSourceType = 'SQL';
  let bulkTargetType = 'SQL';
  let bulkShowingAllTables = false;
  const BULK_TABLE_DISPLAY_LIMIT = 50;

  // ...
  function updateSchemaVisibility() {
    if (!customSchemasCheckbox) return;
    const enabled = customSchemasCheckbox.checked;

    if (schemaFields) {
      schemaFields.style.display = enabled ? '' : 'none';
    }
    if (typeFields) {
      typeFields.style.display = enabled ? '' : 'none';
    }

    // When schemas are driven by YAML (default), keep type dropdowns read-only/hidden
    if (sourceTypeSelect) sourceTypeSelect.disabled = !enabled;
    if (targetTypeSelect) targetTypeSelect.disabled = !enabled;
  }

  function bulkSummaryText(total, selected, displayed) {
    if (!total) {
      return bulkSchemaSelect?.value
        ? `No tables found for schema ${bulkSchemaSelect.value}.`
        : 'Select a schema to load tables.';
    }
    const hiddenCount = total - displayed;
    if (hiddenCount > 0 && !bulkShowingAllTables) {
      return `${total} table(s) available, ${selected} selected. Showing first ${displayed} (${hiddenCount} hidden).`;
    }
    return `${total} table(s) available, ${selected} selected.`;
  }

  function updateBulkShowAllButton(total) {
    if (!bulkShowAllBtn) {
      console.log('bulkShowAllBtn element not found!');
      return;
    }
    console.log('Show all button check:', { total, limit: BULK_TABLE_DISPLAY_LIMIT, shouldShow: total > BULK_TABLE_DISPLAY_LIMIT });
    if (total <= BULK_TABLE_DISPLAY_LIMIT) {
      bulkShowAllBtn.style.display = 'none';
      console.log('Button hidden');
      return;
    }
    bulkShowAllBtn.style.display = 'block';
    bulkShowAllBtn.textContent = bulkShowingAllTables
      ? `Show less (top ${BULK_TABLE_DISPLAY_LIMIT})`
      : `Show all tables (${total})`;
    console.log('Button shown with text:', bulkShowAllBtn.textContent);
  }

  function updateBulkSelectionSummary() {
    if (!bulkTablesSummary) return;
    const total = bulkTablesState.length;
    const selected = bulkTablesState.filter((t) => t.selected).length;
    const displayed = bulkShowingAllTables ? total : Math.min(total, BULK_TABLE_DISPLAY_LIMIT);
    bulkTablesSummary.textContent = bulkSummaryText(total, selected, displayed);
    if (bulkCreateBtn) {
      bulkCreateBtn.textContent = `Create all entities (${selected})`;
      bulkCreateBtn.disabled = !selected;
    }
    if (bulkToggleAllBtn) {
      bulkToggleAllBtn.disabled = !total;
    }
    updateBulkShowAllButton(total);
  }

  function renderBulkTablesList() {
    if (!bulkTablesList) return;
    
    bulkTablesList.innerHTML = '';
    const displayCount = bulkShowingAllTables ? bulkTablesState.length : Math.min(bulkTablesState.length, BULK_TABLE_DISPLAY_LIMIT);
    
    for (let index = 0; index < displayCount; index++) {
      const table = bulkTablesState[index];
      const label = document.createElement('label');
      label.className = 'checkbox';
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.checked = table.selected;
      input.dataset.index = String(index);
      input.addEventListener('change', () => {
        const i = Number(input.dataset.index);
        if (!Number.isNaN(i) && bulkTablesState[i]) {
          bulkTablesState[i].selected = input.checked;
          updateBulkSelectionSummary();
        }
      });
      label.appendChild(input);
      const textNode = document.createTextNode(table.name);
      label.appendChild(textNode);
      bulkTablesList.appendChild(label);
    }
  }

  function resetBulkState() {
    bulkTablesState = [];
    bulkSourceType = 'SQL';
    bulkTargetType = 'SQL';
    bulkShowingAllTables = false;
    if (bulkSchemaSelect) {
      bulkSchemaSelect.innerHTML = '<option value="">Select a schema…</option>';
      bulkSchemaSelect.disabled = true;
    }
    if (bulkTargetSchemaInput) {
      bulkTargetSchemaInput.value = '';
    }
    if (bulkTablesList) {
      bulkTablesList.innerHTML = '';
    }
    if (bulkCreateBtn) {
      bulkCreateBtn.textContent = 'Create all entities (0)';
      bulkCreateBtn.disabled = true;
    }
    if (bulkToggleAllBtn) {
      bulkToggleAllBtn.disabled = true;
    }
    if (bulkShowAllBtn) {
      bulkShowAllBtn.style.display = 'none';
    }
    updateBulkSelectionSummary();
  }



  function buildBulkCreatePayload() {
    if (!bulkPipelineSelect?.value) {
      ui.setBulkMessage('Please select a pipeline first', 'error');
      return null;
    }
    if (!bulkSchemaSelect?.value) {
      ui.setBulkMessage('Please select a source schema first', 'error');
      return null;
    }
    const selectedTables = bulkTablesState.filter((t) => t.selected).map((t) => t.name);
    if (!selectedTables.length) {
      ui.setBulkMessage('Please select at least one table', 'error');
      return null;
    }
    const targetSchema = bulkTargetSchemaInput?.value?.trim() || '';
    if (!targetSchema) {
      ui.setBulkMessage('Please enter a target schema name', 'error');
      return null;
    }
    const chunkSizeInput = document.getElementById('chunk-size');
    const skipErrorsInput = document.getElementById('skip-errors');
    const enableSchedulingInput = document.getElementById('enable-scheduling');
    const createTablesInput = document.getElementById('create-tables');
    return {
      pipelineId: bulkPipelineSelect.value,
      sourceSchema: bulkSchemaSelect.value,
      targetSchema,
      sourceType: bulkSourceType || 'SQL',
      targetType: bulkTargetType || 'SQL',
      tableNames: selectedTables,
      chunkSize: Number(chunkSizeInput?.value || 50),
      skipErrors: !!skipErrorsInput?.checked,
      enableScheduling: !!enableSchedulingInput?.checked,
      createTables: !!createTablesInput?.checked,
    };
  }

  async function runBulkCreate() {
    const payload = buildBulkCreatePayload();
    if (!payload) return;
    ui.setBulkMessage('Starting bulk entity creation…');
    logActivity('Bulk', `Starting bulk entity creation for ${payload.tableNames.length} table(s) from schema ${payload.sourceSchema}`);
    ui.renderLogs();
    try {
      applyBulkCreateResult(await api.bulkCreate(payload));
    } catch (err) {
      ui.setBulkMessage(err.message, 'error');
      logActivity('Bulk', `Bulk entity creation failed: ${err.message}`);
    }
  }

  function wireBulkCreateEvents() {
    if (customSchemasCheckbox && schemaFields) {
      updateSchemaVisibility();
      customSchemasCheckbox.addEventListener('change', updateSchemaVisibility);
    }

    if (corehubRefreshBtn) {
      corehubRefreshBtn.addEventListener('click', () => {
        refreshCorehubOverview();
      });
    }

    if (bulkPipelineSelect) {
      resetBulkState();
      bulkPipelineSelect.addEventListener('change', () => {
        resetBulkState();
        if (bulkLoadSchemasBtn) {
          bulkLoadSchemasBtn.disabled = !bulkPipelineSelect.value;
        }
        if (bulkDownloadYamlBtn) {
          bulkDownloadYamlBtn.disabled = !bulkPipelineSelect.value;
        }
        ui.setBulkMessage('', '');
      });
    }

    if (bulkLoadSchemasBtn && bulkSchemaSelect) {
      bulkLoadSchemasBtn.disabled = !bulkPipelineSelect?.value;
      bulkLoadSchemasBtn.addEventListener('click', async () => {
        if (!bulkPipelineSelect?.value) {
          ui.setBulkMessage('Please select a pipeline first', 'error');
          return;
        }

        bulkLoadSchemasBtn.disabled = true;
        resetBulkState();
        ui.setBulkMessage('Loading source schemas…');
        logActivity('Bulk', `Loading source schemas for pipeline ${bulkPipelineSelect.value}`);

        try {
          const res = await api.bulkListSchemas(bulkPipelineSelect.value);
          const schemas = (res && res.schemas) || [];

          bulkSourceType = (res && res.sourceType) || 'SQL';
          bulkTargetType = (res && res.targetType) || 'SQL';

          bulkSchemaSelect.innerHTML = '<option value="">Select a schema…</option>';
          schemas.forEach((schema) => {
            const opt = document.createElement('option');
            opt.value = schema;
            opt.textContent = schema;
            bulkSchemaSelect.appendChild(opt);
          });
          bulkSchemaSelect.disabled = !schemas.length;

          if (!schemas.length) {
            ui.setBulkMessage('No source schemas found for this pipeline', 'error');
            logActivity('Bulk', `No schemas returned for pipeline ${bulkPipelineSelect.value}`);
          } else {
            ui.setBulkMessage(`Loaded ${schemas.length} schema(s). Select a schema to load tables.`, 'success');
            logActivity('Bulk', `Loaded ${schemas.length} schema(s) for pipeline ${bulkPipelineSelect.value}`);
          }
        } catch (err) {
          ui.setBulkMessage(err.message, 'error');
          logActivity('Bulk', `Failed to load schemas: ${err.message}`);
        } finally {
          if (bulkLoadSchemasBtn) {
            bulkLoadSchemasBtn.disabled = !bulkPipelineSelect?.value;
          }
        }
      });
    }

    if (bulkDownloadYamlBtn) {
      bulkDownloadYamlBtn.addEventListener('click', async () => {
        if (!bulkPipelineSelect?.value) {
          ui.setBulkMessage('Please select a pipeline first', 'error');
          return;
        }
        if (!bulkSchemaSelect || !bulkSchemaSelect.value) {
          ui.setBulkMessage('Please select a source schema first', 'error');
          return;
        }

        const selectedTables = bulkTablesState.filter((t) => t.selected).map((t) => t.name);
        if (!selectedTables.length) {
          ui.setBulkMessage('Please select at least one table', 'error');
          return;
        }

        const targetSchema = bulkTargetSchemaInput?.value?.trim() || '';

        if (!targetSchema) {
          ui.setBulkMessage('Please enter a target schema name', 'error');
          return;
        }

        const payload = {
          pipelineId: bulkPipelineSelect.value,
          sourceSchema: bulkSchemaSelect.value,
          targetSchema: targetSchema,
          tableNames: selectedTables,
        };

        ui.setBulkMessage('Preparing YAML template…');
        logActivity('Bulk', `Generating YAML template for ${selectedTables.length} table(s) in schema ${bulkSchemaSelect.value}`);

        try {
          const { blob, filename } = await api.bulkTemplate(payload);
          downloadBlob(blob, filename);
          ui.setBulkMessage(`Downloaded ${filename}`, 'success');
          logActivity('Bulk', `Downloaded YAML template ${filename}`);
        } catch (err) {
          ui.setBulkMessage(err.message, 'error');
          logActivity('Bulk', `Failed to generate YAML template: ${err.message}`);
        }
      });
    }

    if (bulkSchemaSelect) {
      bulkSchemaSelect.addEventListener('change', async () => {
        if (!bulkSchemaSelect.value) {
          resetBulkState();
          return;
        }

        if (!bulkPipelineSelect?.value) {
          ui.setBulkMessage('Please select a pipeline first', 'error');
          resetBulkState();
          return;
        }

        if (bulkTablesSummary) {
          bulkTablesSummary.textContent = 'Loading tables…';
        }
        if (bulkTablesList) {
          bulkTablesList.innerHTML = '';
        }
        bulkTablesState = [];
        if (bulkCreateBtn) {
          bulkCreateBtn.textContent = 'Create all entities (0)';
          bulkCreateBtn.disabled = true;
        }
        if (bulkToggleAllBtn) {
          bulkToggleAllBtn.disabled = true;
        }

        try {
          const res = await api.bulkListTables(bulkPipelineSelect.value, bulkSchemaSelect.value);
          const tables = (res && res.tables) || [];

          bulkTablesState = tables.map((name) => ({ name, selected: true }));
          bulkShowingAllTables = false;
          renderBulkTablesList();

          updateBulkSelectionSummary();

          if (!tables.length) {
            ui.setBulkMessage(`No tables found for schema ${bulkSchemaSelect.value}`, 'error');
            logActivity('Bulk', `No tables found for schema ${bulkSchemaSelect.value}`);
          } else {
            ui.setBulkMessage('', '');
            logActivity('Bulk', `Loaded ${tables.length} table(s) for schema ${bulkSchemaSelect.value}`);
          }
        } catch (err) {
          ui.setBulkMessage(err.message, 'error');
          logActivity('Bulk', `Failed to load tables: ${err.message}`);
          bulkTablesState = [];
          if (bulkTablesList) {
            bulkTablesList.innerHTML = '';
          }
          updateBulkSelectionSummary();
        }
      });
    }

    if (bulkShowAllBtn) {
      bulkShowAllBtn.addEventListener('click', () => {
        bulkShowingAllTables = !bulkShowingAllTables;
        renderBulkTablesList();
      });
    }

    if (bulkToggleAllBtn) {
      bulkToggleAllBtn.addEventListener('click', () => {
        if (!bulkTablesState.length) return;
        const allSelected = bulkTablesState.every((t) => t.selected);
        const next = !allSelected;
        bulkTablesState.forEach((t) => {
          t.selected = next;
        });
        if (bulkTablesList) {
          const inputs = bulkTablesList.querySelectorAll('input[type="checkbox"]');
          inputs.forEach((input) => {
            input.checked = next;
          });
        }
        updateBulkSelectionSummary();
      });
    }

    if (bulkCreateBtn) {
      bulkCreateBtn.addEventListener('click', () => {
        void runBulkCreate();
      });
    }

  }

  function wireAuthEvents() {
    loginForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      ui.setAuthMessage('Signing in…');
      logActivity('Auth', 'Authenticating with CoreHub…');

      const payload = {
        baseUrl: document.getElementById('corehub-url').value,
        username: document.getElementById('username').value,
        password: document.getElementById('password').value,
        useSsl: document.getElementById('use-ssl').checked,
        skipVerify: document.getElementById('skip-verify').checked,
        enableScheduling: document.getElementById('enable-scheduling').checked,
        createTables: document.getElementById('create-tables').checked,
      };

      // Retry logic for transient network errors
      const maxRetries = 2;
      let lastError = null;

      for (let attempt = 1; attempt <= maxRetries; attempt++) {
        try {
          if (attempt > 1) {
            // Add a small delay before retry
            await new Promise(resolve => setTimeout(resolve, 1000));
            ui.setAuthMessage(`Retrying authentication (attempt ${attempt}/${maxRetries})…`);
            logActivity('Auth', `Retrying authentication (attempt ${attempt}/${maxRetries})…`);
          }

          await api.login(payload);
          ui.setAuthMessage('Authentication successful', 'success');
          logActivity('Auth', 'Authentication successful');
          const snapshot = await api.getState();
          stateManager.updateFromState(snapshot);
          ui.lockAuthFields(true);
          await Promise.all([
            loadPipelines(),
            refreshCorehubOverview(),
          ]);
          return; // Success, exit
        } catch (err) {
          lastError = err;
          // Only retry on network errors, not on authentication failures
          const isNetworkError = err.message.includes('Failed to fetch') || 
                                 err.message.includes('No route to host') ||
                                 err.message.includes('Connection') ||
                                 err.message.includes('Network');

          if (!isNetworkError || attempt === maxRetries) {
            // Don't retry - either it's an auth error or we're out of retries
            break;
          }

          logActivity('Auth', `Network error on attempt ${attempt}, will retry...`);
        }
      }

      // All retries failed
      ui.setAuthMessage(lastError.message, 'error');
      ui.setAuthEnabled(false);
      logActivity('Auth', `Authentication failed: ${lastError.message}`);
    });

    ui.logoutBtn.addEventListener('click', async () => {
      logActivity('Auth', 'Logging out…');
      try {
        await api.logout();
        ui.setAuthMessage('Logged out', 'success');
        logActivity('Auth', 'Logged out successfully');
        ui.setAuthEnabled(false);
        ui.setStatus('idle', 'Not authenticated');
        ui.setConnectionInfo(null, null);
        ui.lockAuthFields(false);
        document.body.classList.remove('is-authenticated');
        const authCard = document.getElementById('auth-card');
        if (authCard) {
          authCard.classList.remove('auth-card--collapsed');
        }
        stateManager.stopPolling();
        ui.renderLogs();
        if (exportPipelineSelect) {
          exportPipelineSelect.innerHTML = '<option value="">Select a pipeline…</option>';
        }
        const configPipelineSelect = document.getElementById('pipeline-id');
        if (configPipelineSelect && configPipelineSelect.tagName === 'SELECT') {
          configPipelineSelect.innerHTML = '<option value="">Select a pipeline…</option>';
        }
        const duplicatePipelineSelect = document.getElementById('duplicate-pipeline-id');
        if (duplicatePipelineSelect && duplicatePipelineSelect.tagName === 'SELECT') {
          duplicatePipelineSelect.innerHTML = '<option value="">Select a pipeline to duplicate…</option>';
        }
        // Clear any selected import files and hide related buttons again
        if (importConfigInput) {
          importConfigInput.value = '';
        }
        if (importAllInput) {
          importAllInput.value = '';
        }
        if (typeof updateImportButtonsVisibility === 'function') {
          updateImportButtonsVisibility();
        }
        stateManager.setYamlFile(null);
      } catch (err) {
        ui.setAuthMessage(err.message, 'error');
        logActivity('Auth', `Logout failed: ${err.message}`);
      }
    });

  }

  function wireConfigAndEntityPlanEvents() {
    yamlInput.addEventListener('change', async (event) => {
      const file = event.target.files?.[0];
      if (!file) return;
      ui.setConfigMessage('Uploading…');
      logActivity('Config', `Uploading ${file.name}…`);
      try {
        const response = await api.uploadYaml(file);
        stateManager.setYamlFile(response.fileId);
        const srcSel = document.getElementById('source-type');
        const tgtSel = document.getElementById('target-type');
        if (srcSel && response.sourceType) srcSel.value = response.sourceType;
        if (tgtSel && response.targetType) tgtSel.value = response.targetType;
        if (typeof updateEntityStepper === 'function') updateEntityStepper(1);
        ui.setConfigMessage(
          response.sourceType || response.targetType
            ? `Uploaded ${response.filename} (types filled from YAML)`
            : `Uploaded ${response.filename}`,
          'success',
        );
        logActivity('Config', `Uploaded ${response.filename}`);
        refreshEntityImportPicker(entityImport);
      } catch (err) {
        ui.setConfigMessage(err.message, 'error');
        stateManager.setYamlFile(null);
        logActivity('Config', `Upload failed: ${err.message}`);
        refreshEntityImportPicker(entityImport);
      }
    });

    configForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (!stateManager.yamlFileId) {
        ui.setConfigMessage('Please upload a YAML or pipeline backup ZIP file first', 'error');
        return;
      }

      const customSchemasEnabled = customSchemasCheckbox ? customSchemasCheckbox.checked : false;
      // Empty field = no override (same as Duplicate Pipeline). Both empty → YAML pairs (auto).
      const sourceSchemaValue = (document.getElementById('source-schema')?.value || '').trim();
      const targetSchemaValue = (document.getElementById('target-schema')?.value || '').trim();

      const selectErr = entityImport?.selectionError?.();
      if (selectErr) {
        ui.setConfigMessage(selectErr, 'error');
        return;
      }

      let planFields = {};
      try {
        planFields = entityImport?.planPayload !== undefined ? entityImport.planPayload() : {};
      } catch (planErr) {
        ui.setConfigMessage(planErr.message, 'error');
        return;
      }

      const payload = {
        pipelineId: document.getElementById('pipeline-id').value,
        sourceSchema: customSchemasEnabled ? sourceSchemaValue : '',
        targetSchema: customSchemasEnabled ? targetSchemaValue : '',
        autoSchemas: !customSchemasEnabled || (!sourceSchemaValue && !targetSchemaValue),
        sourceType: document.getElementById('source-type').value,
        targetType: document.getElementById('target-type').value,
        chunkSize: Number(document.getElementById('chunk-size').value || 50),
        yamlFileId: stateManager.yamlFileId,
        skipErrors: document.getElementById('skip-errors').checked,
        enableScheduling: document.getElementById('enable-scheduling').checked,
        createTables: document.getElementById('create-tables').checked,
        useSsl: document.getElementById('use-ssl').checked,
        skipVerify: document.getElementById('skip-verify').checked,
        ...planFields,
      };

      if (typeof updateEntityStepper === 'function') updateEntityStepper(2);
      ui.setConfigMessage('Starting…');
      ui.setAuthEnabled(false);
      ui.renderLogs();
      ui.renderRunEntitySummary(null);
      stateManager.lastRunSummary = null;
      ui.setStatus('running', 'Running');
      logActivity('Config', `Starting entity creation for pipeline ${payload.pipelineId || '(none)'}…`);

      try {
        await api.startRun(payload);
        stateManager.startPolling();
        ui.setConfigMessage('Entity creation started', 'success');
        logActivity('Config', 'Entity creation started');
      } catch (err) {
        ui.setConfigMessage(err.message, 'error');
        ui.setAuthEnabled(true);
        ui.setStatus('failed', 'Failed to start');
        logActivity('Config', `Failed to start entity creation: ${err.message}`);
      }
    });

  }

  // The export options: the storage key goes with "Include secrets" only, in the request body, once typed twice
  // alike (else an Error, which the export shows instead of starting).
  const exportOptions = () => {
    const includeSecrets = includeSecretsCheckbox?.checked || false;
    const storageKey = typedExportKey(includeSecrets, exportStorageKeyInput?.value || '',
      exportStorageKeyConfirmInput?.value || '');
    return { includeSecrets, storageKey };
  };

  // A download with the warnings about its secrets (masked instead of sealed, the public default key) shown where
  // the export says how it went, and in the log.
  const reportExport = (filename, warnings, what) => {
    if (warnings?.length) {
      showMessage(document.getElementById('export-message'), `Exported ${filename}, but:`, 'warning', warnings);
      warnings.forEach((warning) => logActivity('Export', warning, 'warning'));
    } else {
      ui.setExportMessage(`Exported ${filename}`, 'success');
    }
    logActivity('Export', `${what} completed: ${filename}`);
  };

  // Enter in a storage key field would submit its form (an export, or the entity run of the import card).
  [exportStorageKeyInput, exportStorageKeyConfirmInput, importStorageKeyInput].forEach(
    (input) => input?.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') event.preventDefault();
    }));

  function wireExportStorageKey() {
    if (!includeSecretsCheckbox || !exportStorageKeyInput) return;
    const labels = ['export-storage-key-label', 'export-storage-key-confirm-label', 'export-storage-key-hint']
      .map((id) => document.getElementById(id));
    const toggle = () => {
      const shown = includeSecretsCheckbox.checked;
      labels.forEach((element) => { if (element) element.hidden = !shown; });
      if (!shown) {
        exportStorageKeyInput.value = '';
        if (exportStorageKeyConfirmInput) exportStorageKeyConfirmInput.value = '';
      }
    };
    includeSecretsCheckbox.addEventListener('change', toggle);
    toggle();
  }

  function wireExportEvents() {
    wireExportStorageKey();
    if (exportForm && exportPipelineSelect) {
      exportForm.addEventListener('submit', async (event) => {
        event.preventDefault();
        const pipelineId = exportPipelineSelect.value;
        if (!pipelineId) {
          ui.setExportMessage('Please select a pipeline to export metadata for', 'error');
          return;
        }

        ui.setExportMessage('Exporting metadata…');
         logActivity('Export', `Exporting metadata for pipeline ${pipelineId}…`);
        try {
          const { blob, filename, warnings } = await api.exportPipeline(pipelineId, exportOptions());
          downloadBlob(blob, filename);
          reportExport(filename, warnings, 'Metadata export');
        } catch (err) {
          ui.setExportMessage(err.message, 'error');
          logActivity('Export', `Metadata export failed: ${err.message}`);
        }
      });
    }

    if (ui.exportPipelineFullBtn && exportPipelineSelect) {
      ui.exportPipelineFullBtn.addEventListener('click', async () => {
        const pipelineId = exportPipelineSelect.value;
        if (!pipelineId) {
          ui.setExportMessage('Please select a pipeline to export a full backup for', 'error');
          return;
        }

        ui.setExportMessage('Exporting full backup…');
        logActivity('Export', `Exporting full backup for pipeline ${pipelineId}…`);
        try {
          const { blob, filename, warnings } = await api.exportPipelineFull(pipelineId, exportOptions());
          downloadBlob(blob, filename);
          reportExport(filename, warnings, 'Full backup');
        } catch (err) {
          ui.setExportMessage(err.message, 'error');
          logActivity('Export', `Full backup failed: ${err.message}`);
        }
      });
    }

    if (ui.exportAllBtn) {
      console.log('Export All button found, adding event listener');
      ui.exportAllBtn.addEventListener('click', async () => {
        console.log('Export All button clicked');
        ui.setExportMessage('Exporting all pipelines…');
        logActivity('Export', 'Exporting all pipelines…');
        try {
          const { blob, filename, warnings } = await api.exportAllPipelines(exportOptions());
          console.log('Export All API call successful, filename:', filename);
          downloadBlob(blob, filename);
          reportExport(filename, warnings, 'All pipelines export');
        } catch (err) {
          console.error('Export All failed:', err);
          ui.setExportMessage(err.message, 'error');
          logActivity('Export', `Export all failed: ${err.message}`);
        }
      });
    } else {
      console.error('Export All button not found!');
    }

  }

  function wireBackupImportButtons() {
    if (importConfigInput) {
      importConfigInput.addEventListener('change', updateImportButtonsVisibility);
    }

    if (importAllInput) {
      importAllInput.addEventListener('change', updateImportButtonsVisibility);
    }

    if (importConfigBtnEl && importConfigInput) {
      importConfigBtnEl.addEventListener('click', async () => {
        const file = importConfigInput.files?.[0];
        if (!file) {
          ui.setConfigMessage('Please choose a config file to import', 'error');
          return;
        }

        ui.setConfigMessage('Importing config…');
        logActivity('Config', `Importing config file ${file.name}…`);
        try {
          const result = await api.importConfig(file);
          ui.setConfigMessage(result.message || 'Config imported successfully', 'success');
          logActivity('Config', result.message || 'Config import completed');
        } catch (err) {
          ui.setConfigMessage(err.message, 'error');
          logActivity('Config', `Config import failed: ${err.message}`);
        }
      });
    }

    if (importAllBtnEl && importAllInput) {
      importAllBtnEl.addEventListener('click', async () => {
        const file = importAllInput.files?.[0];
        if (!file) {
          ui.setConfigMessage('Please choose a backup ZIP to import', 'error');
          return;
        }
        const pw = getCustomImportPasswords();
        if (!pw || !Object.keys(pw).length) {
          const adv = document.getElementById('import-advanced-actions');
          if (adv) adv.open = true;
          ui.setConfigMessage(
            'Tip: for masked-password backups use Customize… to enter SOURCE/TARGET passwords first.',
            'error',
          );
        }

        ui.setConfigMessage('Importing full backup…');
        logActivity('Config', `Importing full backup ${file.name}…`);
        try {
          const result = await api.importAll(file, true, getCustomImportPasswords(), importStorageKeyInput?.value);

          // Display logs if present
          if (result.logs && Array.isArray(result.logs)) {
            result.logs.forEach(log => logActivity('Config', log));
          }

          // Warnings do not fail the restore: they are what is left to do, such as signing in to a connection
          // or entering a sealed secret that was not opened
          const warnings = Array.isArray(result.warnings) ? result.warnings : [];
          warnings.forEach(warning => logActivity('Config', warning, 'warning'));

          if (result.success === false) {
            ui.setConfigMessage(result.message || 'Import failed', 'error');
            logActivity('Config', `Full backup import failed: ${result.message}`);
          } else {
            showMessage(document.getElementById('config-message'), result.message || 'Backup imported successfully',
              warnings.length ? 'warning' : 'success', warnings);
            logActivity('Config', result.message || 'Full backup import completed');
          }
        } catch (err) {
          ui.setConfigMessage(paraphraseImportError(err.message), 'error');
          logActivity('Config', `Full backup import failed: ${err.message}`);
        }
      });
    }

  }

  function wireEntityImportPicker() {
    entityImport = initEntityImport({
      root: document.getElementById('entity-customize-root'),
      getContext: () => ({
        pipelineId: document.getElementById('pipeline-id')?.value,
        yamlFileId: stateManager.yamlFileId,
      }),
      getSchemaDefaults: () => {
        if (!customSchemasCheckbox?.checked) return null;
        return {
          sourceSchema: (document.getElementById('source-schema')?.value || '').trim(),
          targetSchema: (document.getElementById('target-schema')?.value || '').trim(),
        };
      },
      setMessage: (msg, kind) => ui.setConfigMessage(msg, kind),
      log: logActivity,
    });
    stateManager.entityImport = entityImport;


    const configPipelineSelect = document.getElementById('pipeline-id');
    if (configPipelineSelect) {
      configPipelineSelect.addEventListener('change', () => {
        refreshEntityImportPicker(entityImport);
      });
    }
    // Debounce input so typing a Target schema does not re-render 77–2000 picker rows per keystroke
    // (each re-render re-arms discovery focus handlers and can amplify target-tables GETs).
    let schemaDefaultsTimer = null;
    const onSchemaDefaultsChange = () => {
      if (schemaDefaultsTimer) clearTimeout(schemaDefaultsTimer);
      schemaDefaultsTimer = setTimeout(() => {
        schemaDefaultsTimer = null;
        entityImport?.applySchemaDefaults?.();
      }, 200);
    };
    const onSchemaDefaultsChangeImmediate = () => {
      if (schemaDefaultsTimer) clearTimeout(schemaDefaultsTimer);
      schemaDefaultsTimer = null;
      entityImport?.applySchemaDefaults?.();
    };
    customSchemasCheckbox?.addEventListener('change', onSchemaDefaultsChangeImmediate);
    document.getElementById('source-schema')?.addEventListener('input', onSchemaDefaultsChange);
    document.getElementById('target-schema')?.addEventListener('input', onSchemaDefaultsChange);
    refreshEntityImportPicker(entityImport);

    initCustomImport({
      fileInput: importAllInput,
      root: document.getElementById('custom-import-root'),
      setMessage: (text, kind) => ui.setConfigMessage(text, kind),
      log: logActivity,
      storageKeyInput: importStorageKeyInput,
    });

  }

  function wireValidateAllBackup() {
    if (validateAllBtnEl && importAllInput) {
      validateAllBtnEl.addEventListener('click', async () => {
        const file = importAllInput.files?.[0];
        if (!file) {
          ui.setConfigMessage('Please choose a backup ZIP to validate', 'error');
          return;
        }

        ui.setConfigMessage('Validating backup…');
        logActivity('Config', `Validating backup ${file.name}…`);
        try {
          const result = await api.validateAll(file, importStorageKeyInput?.value);
          const ok = result.success !== false;
          const text = result.message || '';
          if (text) {
            const lines = text.split('\n');
            ui.renderLogs(lines);
            logActivity('Config', 'Validation output displayed in log');
          }
          ui.setConfigMessage(ok ? 'Validation OK' : 'Validation failed', ok ? 'success' : 'error');
          logActivity('Config', ok ? 'Backup validation OK' : 'Backup validation failed');
        } catch (err) {
          ui.setConfigMessage(paraphraseImportError(err.message), 'error');
          logActivity('Config', `Backup validation failed: ${err.message}`);
        }
      });
    }

  }

  function wireDuplicatePipeline() {
    const duplicateForm = document.getElementById('duplicate-form');
    const duplicatePipelineSelect = document.getElementById('duplicate-pipeline-id');
    const duplicateBtn = document.getElementById('duplicate-btn');
    if (duplicateBtn && !duplicateBtn.dataset.defaultLabel) {
      duplicateBtn.dataset.defaultLabel = duplicateBtn.textContent;
    }

    let duplicateRequestController = null;

    function setDuplicateControlsDisabled(disabled) {
      const controlIds = [
        'duplicate-pipeline-id',
        'duplicate-new-name',
        'customize-agents',
        'duplicate-source-tag',
        'duplicate-target-tag',
        'duplicate-source-host',
        'duplicate-target-host',
        'customize-schemas',
        'duplicate-source-schema',
        'duplicate-target-schema',
      ];
      controlIds.forEach((id) => {
        const el = document.getElementById(id);
        if (!el || el === duplicateBtn) return;
        if (disabled) {
          el.setAttribute('data-prev-disabled', el.disabled ? 'true' : 'false');
          el.disabled = true;
        } else if (el.hasAttribute('data-prev-disabled')) {
          const wasDisabled = el.getAttribute('data-prev-disabled') === 'true';
          el.disabled = wasDisabled;
          el.removeAttribute('data-prev-disabled');
        } else {
          el.disabled = false;
        }
      });
    }

    function setDuplicateBusy(isBusy, label) {
      if (!duplicateBtn) return;
      const defaultLabel = duplicateBtn.dataset.defaultLabel || 'Duplicate Pipeline';
      duplicateBtn.textContent = isBusy ? (label || 'Stop duplication') : defaultLabel;
      if (isBusy) {
        duplicateBtn.classList.add('danger');
      } else {
        duplicateBtn.classList.remove('danger');
      }
      if (!duplicatePipelineSelect) return;
      if (!isBusy) {
        duplicateBtn.disabled = !duplicatePipelineSelect.value;
      }
    }

    function resetDuplicateState() {
      if (duplicateRequestController) {
        duplicateRequestController = null;
      }
      setDuplicateBusy(false);
      setDuplicateControlsDisabled(false);
    }


    function readDuplicateAgentTags(customizeAgentsEnabled) {
      const fallbackSourceTag = duplicateForm.dataset.currentSourceTag || '';
      const fallbackTargetTag = duplicateForm.dataset.currentTargetTag || '';
      return {
        sourceAgentTag: customizeAgentsEnabled
          ? document.getElementById('duplicate-source-tag').value
          : fallbackSourceTag,
        targetAgentTag: customizeAgentsEnabled
          ? document.getElementById('duplicate-target-tag').value
          : fallbackTargetTag,
      };
    }

    function applyDuplicateHostPortOverrides(payload) {
      const sourceHostValue = document.getElementById('duplicate-source-host')?.value?.trim() || '';
      const targetHostValue = document.getElementById('duplicate-target-host')?.value?.trim() || '';
      if (sourceHostValue) {
        payload.sourceHost = sourceHostValue;
        logActivity('duplicate', `Overriding source host to ${sourceHostValue}`);
      }
      if (targetHostValue) {
        payload.targetHost = targetHostValue;
        logActivity('duplicate', `Overriding target host to ${targetHostValue}`);
      }
      const sourcePortValue = document.getElementById('duplicate-source-port')?.value?.trim() || '';
      const targetPortValue = document.getElementById('duplicate-target-port')?.value?.trim() || '';
      if (sourcePortValue) {
        payload.sourcePort = parseInt(sourcePortValue, 10);
        logActivity('duplicate', `Overriding source port to ${sourcePortValue}`);
      }
      if (targetPortValue) {
        payload.targetPort = parseInt(targetPortValue, 10);
        logActivity('duplicate', `Overriding target port to ${targetPortValue}`);
      }
    }

    function applyDuplicateSchemaOverrides(payload) {
      const customizeSchemasToggle = document.getElementById('customize-schemas');
      if (!customizeSchemasToggle?.checked) return;
      const sourceSchemaValue = document.getElementById('duplicate-source-schema')?.value?.trim() || '';
      const targetSchemaValue = document.getElementById('duplicate-target-schema')?.value?.trim() || '';
      if (!(sourceSchemaValue || targetSchemaValue)) return;
      payload.overrideSchemas = true;
      if (sourceSchemaValue) payload.overrideSourceSchema = sourceSchemaValue;
      if (targetSchemaValue) payload.overrideTargetSchema = targetSchemaValue;
      const overrideMsg = [
        sourceSchemaValue ? `source: ${sourceSchemaValue}` : null,
        targetSchemaValue ? `target: ${targetSchemaValue}` : null,
      ].filter(Boolean).join(', ');
      logActivity('duplicate', `Overriding schemas (${overrideMsg})`);
    }

    function buildDuplicatePayload() {
      const pipelineId = document.getElementById('duplicate-pipeline-id').value;
      if (!pipelineId) {
        ui.setDuplicateMessage('Please select a pipeline to duplicate', 'error');
        return null;
      }
      logActivity('duplicate', `Starting duplication for pipeline ${pipelineId}`);
      const sourcePassword = document.getElementById('duplicate-source-password')?.value?.trim() || '';
      const targetPassword = document.getElementById('duplicate-target-password')?.value?.trim() || '';
      if (!sourcePassword || !targetPassword) {
        ui.setDuplicateMessage('Both source and target agent passwords are required.', 'error');
        return null;
      }
      const customizeAgentsEnabled = !!(document.getElementById('customize-agents')?.checked);
      const { sourceAgentTag, targetAgentTag } = readDuplicateAgentTags(customizeAgentsEnabled);
      if (!sourceAgentTag || !targetAgentTag) {
        ui.setDuplicateMessage('Current agent tags are unavailable. Please fetch pipeline details or enable customization.', 'error');
        return null;
      }
      logActivity(
        'duplicate',
        `Cloning with SOURCE tag "${sourceAgentTag}" and TARGET tag "${targetAgentTag}"`
      );
      const newPipelineNameValue = document.getElementById('duplicate-new-name')?.value?.trim() || '';
      const cloneEntitiesToggle = document.getElementById('duplicate-clone-entities');
      const payload = {
        pipelineId,
        newPipelineName: newPipelineNameValue || undefined,
        sourceAgentTag,
        targetAgentTag,
        sourceAgentPassword: sourcePassword,
        targetAgentPassword: targetPassword,
        cloneEntities: cloneEntitiesToggle ? cloneEntitiesToggle.checked : true,
      };
      applyDuplicateHostPortOverrides(payload);
      applyDuplicateSchemaOverrides(payload);
      return payload;
    }

    async function executeDuplicateRequest(payload) {
      duplicateRequestController = new AbortController();
      setDuplicateControlsDisabled(true);
      setDuplicateBusy(true);
      ui.setDuplicateMessage('Duplicating pipeline… exporting configuration and checking agent availability. Click "Stop" to cancel.', 'info');
      logActivity('duplicate', 'Payload sent to backend. Awaiting response…');
      try {
        const result = await api.duplicatePipeline(payload, { signal: duplicateRequestController.signal });
        const duplicatedName = result.newPipelineName || result.pipelineName || '(unnamed pipeline)';
        const duplicatedId = result.newPipelineId || result.pipelineId || '(unknown id)';
        ui.setDuplicateMessage(`Pipeline duplicated successfully: ${duplicatedName} (${duplicatedId})`, 'success');
        logActivity('duplicate', `Duplicate succeeded: ${duplicatedName} (${duplicatedId})`);
        await loadPipelines();
      } catch (err) {
        if (err.name === 'AbortError') {
          ui.setDuplicateMessage('Duplicate request cancelled by user', 'warning');
          logActivity('duplicate', 'Duplicate request cancelled');
        } else {
          ui.setDuplicateMessage(err.message, 'error');
          logActivity('duplicate', `Duplicate failed: ${err.message}`);
        }
      }
      logActivity('duplicate', 'Duplicate flow finished. Resetting UI state.');
      resetDuplicateState();
    }

    async function handleDuplicateSubmit(event) {
      event.preventDefault();
      if (duplicateRequestController) {
        await cancelInFlightDuplicate(duplicateRequestController);
        return;
      }
      const payload = buildDuplicatePayload();
      if (!payload) return;
      await executeDuplicateRequest(payload);
    }

    if (duplicateForm) {
      duplicateForm.addEventListener('submit', (event) => {
        void handleDuplicateSubmit(event);
      });
    }

    // Update duplicate button state when pipeline selection changes
    if (duplicatePipelineSelect) {
      const setCurrentTags = (sourceTag = '', targetTag = '') => {
        const currentSourceTagInput = document.getElementById('duplicate-current-source-tag');
        const currentTargetTagInput = document.getElementById('duplicate-current-target-tag');
        if (currentSourceTagInput) currentSourceTagInput.value = sourceTag || '';
        if (currentTargetTagInput) currentTargetTagInput.value = targetTag || '';
      };

      const clearNewTags = () => {
        const sourceTagInput = document.getElementById('duplicate-source-tag');
        const targetTagInput = document.getElementById('duplicate-target-tag');
        if (sourceTagInput) sourceTagInput.value = '';
        if (targetTagInput) targetTagInput.value = '';
      };

      duplicatePipelineSelect.addEventListener('change', async () => {
        const pipelineId = duplicatePipelineSelect.value;
        const duplicateBtn = document.getElementById('duplicate-btn');
        if (duplicateBtn && !duplicateRequestController) {
          duplicateBtn.disabled = !pipelineId;
        }

        setCurrentTags('', '');
        clearNewTags();

        if (!pipelineId) {
          ui.setDuplicateMessage('', '');
          return;
        }

        ui.setDuplicateMessage('Loading current agent tags…');
        try {
          const response = await fetch(`/api/pipeline/${encodeURIComponent(pipelineId)}/agents`);
          const data = await response.json().catch(() => ({}));
          if (!response.ok) {
            throw new Error(data.detail || 'Failed to load pipeline agents');
          }

          if (duplicateForm) {
            duplicateForm.dataset.currentSourceTag = data.sourceAgentTag || '';
            duplicateForm.dataset.currentTargetTag = data.targetAgentTag || '';
          }

          setCurrentTags(data.sourceAgentTag, data.targetAgentTag);
          if (customizeAgentsCheckbox && !customizeAgentsCheckbox.checked) {
            clearNewTags();
          }
          ui.setDuplicateMessage('', '');
        } catch (err) {
          console.error('Failed to fetch pipeline agents for auto-population:', err);
          ui.setDuplicateMessage(err.message || 'Failed to fetch pipeline agents', 'error');
        }
      });
    }

    const customizeAgentsCheckbox = document.getElementById('customize-agents');
    const agentCustomizationFields = document.getElementById('agent-customization-fields');
    const customizeSchemasCheckbox = document.getElementById('customize-schemas');
    const schemaOverrideFields = document.getElementById('schema-override-fields');

    function updateAgentCustomizationVisibility() {
      if (!customizeAgentsCheckbox || !agentCustomizationFields) return;
      const enabled = customizeAgentsCheckbox.checked;
      agentCustomizationFields.style.display = enabled ? '' : 'none';
      const editableInputs = [
        document.getElementById('duplicate-source-tag'),
        document.getElementById('duplicate-target-tag'),
      ];
      editableInputs.forEach((input) => {
        if (!input) return;
        input.disabled = !enabled;
        if (enabled) {
          input.setAttribute('required', 'required');
        } else {
          input.removeAttribute('required');
          input.value = '';
        }
      });
    }


    function updateSchemaOverrideVisibility() {
      if (!customizeSchemasCheckbox || !schemaOverrideFields) return;
      const enabled = customizeSchemasCheckbox.checked;
      schemaOverrideFields.style.display = enabled ? '' : 'none';
      if (enabled) {
        schemaOverrideFields.removeAttribute('hidden');
      } else if (!schemaOverrideFields.hasAttribute('hidden')) {
        schemaOverrideFields.setAttribute('hidden', '');
      }
      const inputs = [
        document.getElementById('duplicate-source-schema'),
        document.getElementById('duplicate-target-schema'),
      ];
      inputs.forEach((input) => {
        if (!input) return;
        input.disabled = !enabled;
        if (!enabled) {
          input.value = '';
        }
      });
    }

    if (customizeAgentsCheckbox) {
      updateAgentCustomizationVisibility();
      customizeAgentsCheckbox.addEventListener('change', updateAgentCustomizationVisibility);
    }
    if (customizeSchemasCheckbox) {
      updateSchemaOverrideVisibility();
      customizeSchemasCheckbox.addEventListener('change', updateSchemaOverrideVisibility);
    }
  }

  wireBulkCreateEvents();
  wireAuthEvents();
  wireConfigAndEntityPlanEvents();
  wireExportEvents();
  wireBackupImportButtons();
  wireEntityImportPicker();
  wireValidateAllBackup();
  wireDuplicatePipeline();
}
async function loadPipelines() {
  const exportSelect = document.getElementById('export-pipeline-id');
  const configSelect = document.getElementById('pipeline-id');
  const bulkSelect = document.getElementById('bulk-pipeline-id');
  const duplicateSelect = document.getElementById('duplicate-pipeline-id');
  const gs1Select = document.getElementById('gs1-pipeline-id');
  if (!exportSelect && !configSelect && !bulkSelect && !duplicateSelect && !gs1Select) return;

  try {
    const data = await api.listPipelines();
    const pipelines = data.pipelines || [];

    // Update connection info in header
    const corehubUrl = document.getElementById('corehub-url')?.value || '';
    ui.setConnectionInfo(corehubUrl, pipelines.length);

    // Sort pipelines by name, then by ID if names are the same
    pipelines.sort((a, b) => {
      const nameA = (a.name || '').toLowerCase();
      const nameB = (b.name || '').toLowerCase();
      if (nameA !== nameB) {
        return nameA.localeCompare(nameB);
      }
      return a.id.localeCompare(b.id);
    });

    const populateSelect = (selectEl) => {
      if (!selectEl) return;
      selectEl.disabled = false;
      const placeholder = selectEl.id === 'duplicate-pipeline-id' ? 'Select a pipeline to duplicate…' : 'Select a pipeline…';
      selectEl.innerHTML = `<option value="">${placeholder}</option>`;
      pipelines.forEach((p) => {
        const pipelineId = p.pipelineId || p.id || p.pipeline_id;
        if (!pipelineId) return;
        const opt = document.createElement('option');
        opt.value = pipelineId;
        const displayId = pipelineId.length > 12 ? pipelineId.slice(0, 8) + '…' : pipelineId;
        const label = p.name ? `${p.name} (${displayId})` : pipelineId;
        opt.textContent = label;
        selectEl.appendChild(opt);
      });
    };

    populateSelect(exportSelect);
    populateSelect(configSelect);
    populateSelect(bulkSelect);
    populateSelect(duplicateSelect);
    populateSelect(gs1Select);
  } catch (err) {
    console.error(err);
    ui.setExportMessage(err.message, 'error');
    ui.setDuplicateMessage(err.message, 'error');
  }
}

// ── AI Studio settings backup ───────────────────────────────────────────────
const AI_SETTINGS_MIN_PASSPHRASE = 12;

function showMessage(element, text, type = '', details = []) {
  if (!element) return;
  element.className = `message${type ? ' ' + type : ''}`;
  element.textContent = text;
  if (details.length) {
    const list = document.createElement('ul');
    details.forEach((detail) => {
      const item = document.createElement('li');
      item.textContent = detail;
      list.appendChild(item);
    });
    element.appendChild(list);
  }
}

function downloadBlob(blob, filename) {
  const url = window.URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.URL.revokeObjectURL(url);
}

function initAiSettings() {
  const exportForm = document.getElementById('ai-settings-export-form');
  const includeSecrets = document.getElementById('ai-settings-include-secrets');
  const exportPassphraseLabel = document.getElementById('ai-settings-export-passphrase-label');
  const exportPassphraseHint = document.getElementById('ai-settings-export-passphrase-hint');
  const exportPassphrase = document.getElementById('ai-settings-export-passphrase');
  const exportPasswordLabel = document.getElementById('ai-settings-export-password-label');
  const exportPasswordHint = document.getElementById('ai-settings-export-password-hint');
  const exportPassword = document.getElementById('ai-settings-export-password');
  const exportButton = document.getElementById('ai-settings-export-btn');
  const exportMessage = document.getElementById('ai-settings-export-message');
  const importFile = document.getElementById('ai-settings-import-file');
  const importPassphrase = document.getElementById('ai-settings-import-passphrase');
  const checkButton = document.getElementById('ai-settings-check-btn');
  const importButton = document.getElementById('ai-settings-import-btn');
  const importMessage = document.getElementById('ai-settings-import-message');
  if (!exportForm || !importFile) return;

  includeSecrets.addEventListener('change', () => {
    exportPassphraseLabel.hidden = !includeSecrets.checked;
    exportPassphraseHint.hidden = !includeSecrets.checked;
    exportPassphrase.required = includeSecrets.checked;
    exportPasswordLabel.hidden = !includeSecrets.checked;
    exportPasswordHint.hidden = !includeSecrets.checked;
    exportPassword.required = includeSecrets.checked;
    if (!includeSecrets.checked) exportPassword.value = '';
    if (includeSecrets.checked) exportPassphrase.focus();
  });

  exportForm.addEventListener('submit', async (event) => {
    event.preventDefault();
    const withSecrets = includeSecrets.checked;
    if (withSecrets && exportPassphrase.value.length < AI_SETTINGS_MIN_PASSPHRASE) {
      showMessage(exportMessage, `The passphrase must be at least ${AI_SETTINGS_MIN_PASSPHRASE} characters long`, 'error');
      exportPassphrase.focus();
      return;
    }
    if (withSecrets && !exportPassword.value) {
      showMessage(exportMessage, 'Enter your Core Hub password: Core Hub asks for it again to export secrets', 'error');
      exportPassword.focus();
      return;
    }
    exportButton.disabled = true;
    showMessage(exportMessage, 'Exporting AI settings…');
    try {
      const { blob, filename } = await api.exportAiSettings(withSecrets, exportPassphrase.value, exportPassword.value);
      downloadBlob(blob, filename);
      showMessage(exportMessage, `Exported ${filename} ${withSecrets ? 'with sealed secrets' : 'without secrets'}`, 'success');
      logActivity('AI settings', `Exported ${filename}`);
    } catch (err) {
      showMessage(exportMessage, err.message, 'error');
      logActivity('AI settings', `Export failed: ${err.message}`);
    } finally {
      // The password is asked again for every export with secrets, never kept in the page.
      exportPassword.value = '';
      exportButton.disabled = false;
    }
  });

  importFile.addEventListener('change', () => {
    const ready = Boolean(importFile.files?.length);
    checkButton.disabled = !ready;
    importButton.disabled = !ready;
  });

  const runImport = async (dryRun) => {
    const file = importFile.files?.[0];
    if (!file) return;
    checkButton.disabled = true;
    importButton.disabled = true;
    showMessage(importMessage, dryRun ? 'Checking the backup…' : 'Restoring AI settings…');
    try {
      const result = await api.importAiSettings(file, importPassphrase.value, dryRun);
      showMessage(importMessage, result.message || 'Done', 'success', result.logs || []);
      logActivity('AI settings', `${dryRun ? 'Checked' : 'Restored'} ${file.name}: ${result.message}`);
    } catch (err) {
      showMessage(importMessage, err.message, 'error');
      logActivity('AI settings', `${dryRun ? 'Check' : 'Restore'} failed: ${err.message}`);
    } finally {
      checkButton.disabled = false;
      importButton.disabled = false;
    }
  };
  checkButton.addEventListener('click', () => runImport(true));
  importButton.addEventListener('click', () => runImport(false));
}

// ── MCP one-click setup ─────────────────────────────────────────────────────
function initMcpSetup() {
  const installBtn = document.getElementById('mcp-install-btn');
  const messageEl = document.getElementById('mcp-setup-message');
  if (!installBtn) return;

  const clients = ['claude', 'windsurf', 'cursor'];

  const setMessage = (text, type = '') => {
    if (!messageEl) return;
    messageEl.textContent = text;
    messageEl.className = `form-message ${type}`.trim();
  };

  const describeStatus = (info) => {
    if (info.installed) return '— configured ✓';
    if (info.detected) return '— detected';
    return '— not detected';
  };

  const refreshStatus = async () => {
    try {
      const res = await fetch('/api/mcp/status');
      if (!res.ok) return;
      const status = await res.json();
      clients.forEach((client) => {
        const checkbox = document.getElementById(`mcp-client-${client}`);
        const statusEl = document.getElementById(`mcp-status-${client}`);
        const info = status[client] || {};
        if (statusEl) {
          statusEl.textContent = describeStatus(info);
        }
        if (checkbox) {
          checkbox.checked = Boolean(info.detected && !info.installed);
        }
      });
    } catch (err) {
      console.error('MCP status check failed', err);
    }
  };

  installBtn.addEventListener('click', async () => {
    const selected = clients.filter(
      (client) => document.getElementById(`mcp-client-${client}`)?.checked,
    );
    if (!selected.length) {
      setMessage('Select at least one client to configure', 'error');
      return;
    }
    setMessage('Configuring…');
    installBtn.disabled = true;
    try {
      const res = await fetch('/api/mcp/install', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ clients: selected }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || 'MCP setup failed');
      }
      setMessage(data.message || 'MCP server configured', 'success');
      await refreshStatus();
    } catch (err) {
      setMessage(err.message, 'error');
    } finally {
      installBtn.disabled = false;
    }
  });

  refreshStatus().catch((err) => console.error('MCP status check failed', err));
}

initTabs();
bindEvents();
updateImportButtonsVisibility();
initMcpSetup();
initAiSettings();
initGs1Import({
  setMessage: (text, type = '') => showMessage(document.getElementById('gs1-import-message'), text, type),
  log: (message) => logActivity('GS1 import', message),
});
initialize();
