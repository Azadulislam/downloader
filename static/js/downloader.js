// Shared behaviour for the video and playlist downloader pages.
// Keeps format/preset rendering and payload building in one place so the two
// pages do not duplicate logic.
window.Downloader = (function () {
  const App = window.App;

  // Audio-only formats reported for the current video; used to populate the
  // "merge audio" picker shown for video-only formats.
  let audioFormats = [];

  function formatLabel(f) {
    const codecs = `${f.vcodec || '—'}/${f.acodec || '—'}`;
    return `${f.resolution} · ${f.ext || '—'} · ${codecs} · ${
      f.filesize_display || 'size unknown'
    } · ${f.kind} [${f.format_id}]`;
  }

  function audioFormatLabel(f) {
    return `${f.resolution} · ${f.ext || '—'} · ${f.acodec || '—'} · ${
      f.filesize_display || 'size unknown'
    } [${f.format_id}]`;
  }

  function kindBadge(kind) {
    if (kind === 'video+audio') return '<span class="badge text-bg-primary">video + audio</span>';
    if (kind === 'video only') return '<span class="badge text-bg-warning">video only</span>';
    if (kind === 'audio only') return '<span class="badge text-bg-info">audio only</span>';
    return '<span class="badge text-bg-secondary">unknown</span>';
  }

  function renderPresets(presets, defaultKey) {
    return (presets || [])
      .map((p) => {
        const disabled = p.available === false ? ' disabled' : '';
        const selected = p.key === defaultKey ? ' selected' : '';
        const label = p.available === false ? `${p.label} — not available` : p.label;
        return `<option value="${App.escapeHtml(p.key)}" data-label="${App.escapeHtml(
          p.label
        )}"${disabled}${selected}>${App.escapeHtml(label)}</option>`;
      })
      .join('');
  }

  function renderAudioFormatOptions() {
    const options = ['<option value="">Best available audio (recommended)</option>'];
    audioFormats.forEach((f) => {
      options.push(
        `<option value="${App.escapeHtml(f.format_id)}">${App.escapeHtml(audioFormatLabel(f))}</option>`
      );
    });
    return options.join('');
  }

  function renderFormatTable(formats) {
    audioFormats = (formats || []).filter((f) => f.has_audio && !f.has_video);
    if (!formats || !formats.length) {
      return '<div class="text-muted small">No downloadable formats were reported for this video.</div>';
    }
    const rows = formats
      .map(
        (f) => `<tr>
          <td><input class="form-check-input" type="radio" name="format-choice" value="${App.escapeHtml(
            f.format_id
          )}" data-has-audio="${f.has_audio}" data-has-video="${
            f.has_video
          }" data-label="${App.escapeHtml(formatLabel(f))}"></td>
          <td>${App.escapeHtml(f.resolution)}</td>
          <td><code>${App.escapeHtml(f.format_id)}</code></td>
          <td>${App.escapeHtml(f.ext || '—')}</td>
          <td>${App.escapeHtml(f.vcodec || '—')}</td>
          <td>${App.escapeHtml(f.acodec || '—')}</td>
          <td>${App.escapeHtml(f.filesize_display || '—')}</td>
          <td>${kindBadge(f.kind)}</td>
        </tr>`
      )
      .join('');
    return `<div class="table-responsive"><table class="table table-formats table-hover align-middle mb-0">
      <thead><tr>
        <th style="width:2rem"></th><th>Resolution</th><th>Format ID</th><th>Ext</th>
        <th>Video codec</th><th>Audio codec</th><th>Size</th><th>Contains</th>
      </tr></thead>
      <tbody>${rows}</tbody></table></div>`;
  }

  function currentMode() {
    const el = document.querySelector('input[name="format-mode"]:checked');
    return el ? el.value : 'preset';
  }

  function selectMode(mode) {
    const el = document.querySelector(`input[name="format-mode"][value="${mode}"]`);
    if (el && !el.checked) {
      el.checked = true;
      el.dispatchEvent(new Event('change', { bubbles: true }));
    }
  }

  function selectedFormatRadio() {
    return document.querySelector('input[name="format-choice"]:checked');
  }

  // The audio picker is only relevant for video-only formats, which must be
  // merged with an audio stream using FFmpeg.
  function syncAudioPanel() {
    const panel = document.getElementById('audio-format-panel');
    if (!panel) return;
    const radio = selectedFormatRadio();
    const needsAudio =
      !!radio && radio.dataset.hasVideo === 'true' && radio.dataset.hasAudio === 'false';
    panel.classList.toggle('d-none', !needsAudio);
    if (needsAudio) {
      const select = document.getElementById('audio-format-select');
      if (select && select.dataset.populated !== 'true') {
        select.innerHTML = renderAudioFormatOptions();
        select.dataset.populated = 'true';
      }
    }
  }

  function initFormatChooser() {
    const presetPanel = document.getElementById('preset-panel');
    const formatPanel = document.getElementById('format-panel');
    function sync() {
      const mode = currentMode();
      if (presetPanel) presetPanel.classList.toggle('d-none', mode !== 'preset');
      if (formatPanel) formatPanel.classList.toggle('d-none', mode !== 'format');
    }
    document
      .querySelectorAll('input[name="format-mode"]')
      .forEach((el) => el.addEventListener('change', sync));
    // Picking a row in the format table switches to "specific format" mode and
    // updates the audio merge picker.
    document.querySelectorAll('input[name="format-choice"]').forEach((el) =>
      el.addEventListener('change', () => {
        selectMode('format');
        syncAudioPanel();
      })
    );
    sync();
    syncAudioPanel();
  }

  function buildFormatPayload(base) {
    const payload = Object.assign({}, base);
    if (currentMode() === 'format') {
      const radio = selectedFormatRadio();
      if (!radio) {
        throw new Error('Choose a format from the table, or switch back to a quality preset.');
      }
      payload.format_mode = 'format';
      payload.format_id = radio.value;
      payload.has_audio = radio.dataset.hasAudio === 'true';
      payload.has_video = radio.dataset.hasVideo === 'true';
      if (payload.has_audio === false && payload.has_video === true) {
        const audioSelect = document.getElementById('audio-format-select');
        const audioId = audioSelect ? audioSelect.value : '';
        if (audioId) payload.audio_format_id = audioId;
      }
      payload.quality_label = radio.dataset.label;
    } else {
      const select = document.getElementById('preset-select');
      const key = select.value;
      const option = select.selectedOptions[0];
      const label = option ? option.dataset.label : key;
      if (key === 'audio') {
        payload.format_mode = 'audio';
      } else {
        payload.format_mode = 'preset';
        payload.preset = key;
      }
      payload.quality_label = label;
    }
    return payload;
  }

  function loadOutputDirs(selectEl) {
    if (!selectEl) return Promise.resolve();
    return App.api('/api/output-dirs/').then(({ data }) => {
      if (!data || !data.ok) return;
      selectEl.innerHTML = data.entries
        .map(
          (entry) =>
            `<option value="${App.escapeHtml(entry.path)}"${entry.current ? ' selected' : ''}>${App.escapeHtml(
              entry.name
            )}</option>`
        )
        .join('');
    });
  }

  function startDownload(payload) {
    return App.api('/api/downloads/', { method: 'POST', data: payload });
  }

  function cancelTask(taskId) {
    return App.api(`/api/downloads/${taskId}/cancel/`, { method: 'POST' });
  }

  return {
    formatLabel,
    renderPresets,
    renderFormatTable,
    currentMode,
    selectMode,
    initFormatChooser,
    buildFormatPayload,
    loadOutputDirs,
    startDownload,
    cancelTask,
  };
})();
