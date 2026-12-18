// Shared front-end helpers: CSRF handling, JSON API calls and task rendering.
window.App = (function () {
  const STATUS_META = {
    queued: { label: 'Queued', cls: 'text-bg-secondary' },
    downloading: { label: 'Downloading', cls: 'text-bg-primary' },
    processing: { label: 'Processing', cls: 'text-bg-info' },
    completed: { label: 'Completed', cls: 'text-bg-success' },
    failed: { label: 'Failed', cls: 'text-bg-danger' },
    cancelled: { label: 'Cancelled', cls: 'text-bg-warning' },
  };

  function csrfToken() {
    const el = document.querySelector('#csrf-holder input[name=csrfmiddlewaretoken]');
    return el ? el.value : '';
  }

  async function api(url, options = {}) {
    const method = (options.method || 'GET').toUpperCase();
    const opts = { method, headers: {} };
    if (method !== 'GET') {
      opts.headers['X-CSRFToken'] = csrfToken();
    }
    if (options.data !== undefined) {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(options.data);
    }
    let response;
    try {
      response = await fetch(url, opts);
    } catch (err) {
      return { status: 0, ok: false, data: { ok: false, error: 'Network error: ' + err.message } };
    }
    let payload;
    try {
      payload = await response.json();
    } catch (err) {
      payload = { ok: false, error: 'The server returned an unexpected response.' };
    }
    return { status: response.status, ok: response.ok, data: payload };
  }

  function escapeHtml(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function formatBytes(bytes) {
    if (!bytes || bytes <= 0) return '';
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let value = bytes;
    let i = 0;
    while (value >= 1024 && i < units.length - 1) {
      value /= 1024;
      i += 1;
    }
    return (i === 0 ? value.toFixed(0) : value.toFixed(1)) + ' ' + units[i];
  }

  function formatDuration(seconds) {
    if (seconds == null) return '';
    const total = Math.floor(seconds);
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    if (h) return `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
    return `${m}:${String(s).padStart(2, '0')}`;
  }

  function statusBadge(status) {
    const meta = STATUS_META[status] || { label: status || 'Unknown', cls: 'text-bg-secondary' };
    return `<span class="badge ${meta.cls}">${escapeHtml(meta.label)}</span>`;
  }

  function taskTitle(task) {
    if (task.kind === 'playlist') return task.playlist_title || task.title || 'Playlist';
    return task.title || (task.current_video && task.current_video.title) || 'Video';
  }

  function progressSection(task) {
    const finished = ['completed', 'failed', 'cancelled'].includes(task.status);
    const active = ['downloading', 'processing'].includes(task.status);
    // An unknown total must never be rendered as a fabricated "0%": show an
    // indeterminate bar until yt-dlp reports a real percentage.
    const known = task.percentage != null;
    const indeterminate = !known && !finished;
    const percent = known ? Number(task.percentage) : 0;

    const barClasses = ['progress-bar'];
    if (indeterminate) {
      barClasses.push('progress-bar-striped', 'progress-bar-animated', 'bg-secondary');
    } else if (active) {
      barClasses.push('progress-bar-striped', 'progress-bar-animated');
    }
    const barStyle = indeterminate ? 'width:100%' : `width:${percent}%`;
    const barLabel = indeterminate ? '' : `${percent.toFixed(0)}%`;
    const aria = indeterminate
      ? 'aria-valuemin="0" aria-valuemax="100"'
      : `aria-valuenow="${percent}" aria-valuemin="0" aria-valuemax="100"`;

    const meta = [];
    if (task.speed) meta.push(`<i class="bi bi-speedometer2"></i> ${escapeHtml(task.speed)}`);
    if (task.eta) meta.push(`<i class="bi bi-hourglass-split"></i> ETA ${escapeHtml(task.eta)}`);
    if (task.total_videos > 1) meta.push(`${task.completed_videos}/${task.total_videos} videos`);
    if (task.current_video && task.current_video.title) {
      meta.push(`Now: ${escapeHtml(task.current_video.title)}`);
    }

    let html = `
      <div class="progress mb-2" role="progressbar" ${aria}${
      indeterminate ? ' title="Total size unknown"' : ''
    }>
        <div class="${barClasses.join(' ')}" style="${barStyle}">${barLabel}</div>
      </div>
      <div class="small text-muted">${
        meta.join(' &middot; ') || (indeterminate ? 'Working…' : 'Waiting to start…')
      }</div>`;

    if (task.error) {
      html += `<div class="alert alert-danger py-1 px-2 mt-2 mb-0 small">${escapeHtml(task.error)}</div>`;
    }
    if (task.items && task.items.length) {
      html += '<div class="mt-2" style="max-height:240px;overflow:auto">';
      html += task.items
        .map(
          (item) => `
        <div class="d-flex align-items-center gap-2 small py-1 border-bottom border-secondary-subtle">
          <span class="text-muted" style="width:2.2rem">${item.index}.</span>
          <span class="flex-grow-1 text-truncate">${escapeHtml(item.title || item.url)}</span>
          ${
            item.status === 'downloading' && item.percentage
              ? `<span class="text-muted">${Number(item.percentage).toFixed(0)}%</span>`
              : ''
          }
          ${statusBadge(item.status)}
        </div>`
        )
        .join('');
      html += '</div>';
    }
    return html;
  }

  function renderTaskCard(task, opts = {}) {
    const finished = ['completed', 'failed', 'cancelled'].includes(task.status);
    const cancel =
      opts.cancelable && !finished
        ? `<button type="button" class="btn btn-sm btn-outline-danger ms-2 cancel-task" data-task-id="${escapeHtml(
            task.task_id
          )}"><i class="bi bi-x-circle"></i> Cancel</button>`
        : '';
    const created = task.created_at ? new Date(task.created_at * 1000).toLocaleString() : '';
    return `
      <div class="card mb-3" data-task-id="${escapeHtml(task.task_id)}">
        <div class="card-body">
          <div class="d-flex justify-content-between align-items-start gap-2 mb-2">
            <div class="min-w-0">
              <div class="fw-semibold text-truncate">${escapeHtml(taskTitle(task))}</div>
              <div class="small text-muted text-truncate">${escapeHtml(task.quality || '')}${
      created ? ' &middot; ' + escapeHtml(created) : ''
    }</div>
            </div>
            <div class="text-end text-nowrap">${statusBadge(task.status)}${cancel}</div>
          </div>
          ${progressSection(task)}
        </div>
      </div>`;
  }

  function pollTask(taskId, { onUpdate, onFinish, onError, interval = 1000, maxErrors = 5 } = {}) {
    let stopped = false;
    let errors = 0;

    async function tick() {
      if (stopped) return;
      const { status, data } = await api(`/api/downloads/${taskId}/`);
      if (stopped) return;

      if (!data || !data.ok || !data.task) {
        const message = (data && data.error) || 'Could not read the download status.';
        errors += 1;
        // A 4xx means the task id is unknown or expired, so retrying cannot
        // help; transient failures are retried a few times before giving up.
        const definitive = status >= 400 && status < 500;
        if (definitive || errors >= maxErrors) {
          stopped = true;
          if (onError) onError(message);
          return;
        }
        setTimeout(tick, interval);
        return;
      }

      errors = 0;
      if (onUpdate) onUpdate(data.task);
      if (['completed', 'failed', 'cancelled'].includes(data.task.status)) {
        if (onFinish) onFinish(data.task);
        return;
      }
      setTimeout(tick, interval);
    }

    tick();
    return function stop() {
      stopped = true;
    };
  }

  return {
    api,
    csrfToken,
    escapeHtml,
    formatBytes,
    formatDuration,
    statusBadge,
    taskTitle,
    progressSection,
    renderTaskCard,
    pollTask,
  };
})();
