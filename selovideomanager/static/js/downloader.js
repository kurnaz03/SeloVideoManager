(() => {
  const form = document.querySelector("[data-download-form]");
  const body = document.querySelector("[data-download-jobs]");
  const message = document.querySelector("[data-download-message]");
  const sourceSelect = document.querySelector("[data-download-source]");
  const serverSelect = document.querySelector("[data-download-server]");
  const targetSelect = document.querySelector("[data-download-target]");
  const qualityField = document.querySelector("[data-quality-field]");
  const qualitySelect = document.querySelector("#download-quality");
  const categoryBlocks = [...document.querySelectorAll("[data-category-for]")];
  const seriesCategory = document.querySelector("#series-category");
  const seriesSelect = document.querySelector("[data-series-select]");
  const seasonSelect = document.querySelector("[data-season-select]");
  const episodeFields = document.querySelector("[data-episode-fields]");
  const episodeNumber = document.querySelector("[data-episode-number]");
  const episodeName = document.querySelector("[data-episode-name]");
  const manualSeries = document.querySelector("[data-manual-series]");
  const manualFields = document.querySelector("[data-manual-series-fields]");
  const manualName = document.querySelector("[data-manual-series-name]");
  const manualSeason = document.querySelector("[data-manual-season-number]");
  const existingSeries = document.querySelector("[data-existing-series]");
  const movieTitleInput = document.querySelector("[data-movie-title]");
  const movieSuggestions = document.querySelector("[data-movie-suggestions]");
  const movieSearchStatus = document.querySelector("[data-movie-search-status]");
  const moviePreview = document.querySelector("[data-movie-preview]");
  const moviePoster = document.querySelector("[data-movie-poster]");
  const moviePreviewTitle = document.querySelector("[data-movie-preview-title]");
  const moviePreviewYear = document.querySelector("[data-movie-preview-year]");
  const moviePreviewOverview = document.querySelector("[data-movie-preview-overview]");
  let selectedMovie = null;
  let movieSearchTimer = null;
  let movieSearchSequence = 0;
  const csrf = form.dataset.csrf || "";
  let dlcSelection = "";
  const dlcForm = document.querySelector("[data-dlc-form]");
  const dlcResults = document.querySelector("[data-dlc-results]");
  const dlcGroup = document.querySelector("#dlc-group");
  const dlcStatus = document.querySelector("[data-dlc-status]");
  let dlcGroups = [];
  dlcForm.addEventListener("submit", async event => {
    event.preventDefault();
    dlcResults.hidden = true;
    dlcStatus.textContent = "Reading DLC links…";
    try {
      const response = await fetch("/downloader/dlc-preview", {
        method: "POST", headers: {"X-CSRFToken": csrf}, body: new FormData(dlcForm)
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "Could not read DLC.");
      dlcGroups = data.groups;
      dlcGroup.replaceChildren();
      dlcGroups.forEach((group, index) => {
        const option = new Option(group.title + (group.count > 1 ? " · " + group.count + " parça" : "") +
          (group.error ? " · Eksik parça" : ""), String(index));
        option.disabled = !!group.error;
        dlcGroup.add(option);
      });
      const valid = dlcGroups.findIndex(group => !group.error);
      if (valid < 0) throw new Error("No complete downloadable file group found.");
      dlcGroup.value = String(valid);
      dlcResults.hidden = false;
      dlcStatus.textContent = dlcGroups.length + " dosya grubu bulundu.";
    } catch (error) { dlcStatus.textContent = error.message || "Could not read DLC."; }
  });
  document.querySelector("[data-dlc-use]").addEventListener("click", () => {
    const group = dlcGroups[Number(dlcGroup.value)];
    if (!group || !group.selection || group.error) return;
    sourceSelect.value = "ddownload";
    form.elements.url.value = group.url;
    dlcSelection = group.selection;
    updateFormOptions();
    dlcStatus.textContent = "Selection transferred. Select a destination and add it to the queue.";
    targetSelect.focus();
  });
  form.elements.url.addEventListener("input", () => { dlcSelection = ""; delete form.dataset.playlistItemId; });
  sourceSelect.addEventListener("change", () => { delete form.dataset.playlistItemId; });
  const escapeHtml = value => String(value).replace(/[&<>"']/g, char => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  })[char]);
  const labels = {
    pending_confirmation: "Onay bekliyor", queued: "Queued", downloading: "Downloading", paused: "Stopped", cancelling: "Cancelling", cancelled: "Cancelled", completed: "Completed", failed: "Error"
  };
  const qualityLabels = {
    best: "Highest", "1080": "1920×1080", "720": "1280×720", "480": "854×480"
  };
  function updateFormOptions() {
    const source = sourceSelect.value;
    const fields = document.querySelector("[data-download-fields]");
    fields.hidden = source === "m3u";
    fields.disabled = source === "m3u";
    document.querySelector("[data-torrent-options]").hidden = source !== "torrent";
    const torrentFile = document.querySelector("[data-torrent-file]");
    torrentFile.disabled = source !== "torrent";
    const hasTorrentFile = source === "torrent" && torrentFile.files.length > 0;
    form.elements.url.disabled = hasTorrentFile;
    form.elements.url.required = !hasTorrentFile;
    const stopSharing = document.querySelector("[data-torrent-stop]");
    document.querySelector("[data-torrent-duration]").hidden = stopSharing.checked;
    document.querySelector("#torrent-minutes").disabled = source !== "torrent" || stopSharing.checked;
    document.querySelector("[data-hls-audio]").hidden = source !== "hls";
    document.querySelector("[data-archive-options]").hidden = !["direct", "ddownload"].includes(source);
    form.elements.archive_password.disabled = !["direct", "ddownload"].includes(source);
    const remoteSupported = ["youtube", "direct", "torrent"].includes(source);
    for (const option of serverSelect.options) {
      if (!["auto", "main"].includes(option.value)) option.disabled = !remoteSupported || (source === "torrent" && Number(option.dataset.agentVersion || 0) < 26);
    }
    if ((!remoteSupported || serverSelect.selectedOptions[0]?.disabled) && !["auto", "main"].includes(serverSelect.value)) serverSelect.value = "main";
    const target = targetSelect.value;
    const seriesTarget = target === "series";
    qualityField.hidden = source !== "youtube";
    qualitySelect.disabled = source !== "youtube";
    for (const block of categoryBlocks) {
      const visible = block.dataset.categoryFor === target;
      block.hidden = !visible;
      const select = block.querySelector("[data-category-select]");
      select.disabled = !visible;
      select.required = visible;
    }
    const movieTarget = target === "movie";
    movieTitleInput.disabled = !movieTarget;
    movieTitleInput.required = movieTarget;
    const manual = seriesTarget && manualSeries.checked;
    manualFields.hidden = !manual;
    existingSeries.hidden = manual;
    manualName.disabled = manualSeason.disabled = !manual;
    manualName.required = manualSeason.required = manual;
    seriesSelect.disabled = !seriesTarget || manual || !seriesCategory.value || seriesSelect.options.length < 2;
    seriesSelect.required = seriesTarget && !manual;
    seasonSelect.disabled = !seriesTarget || manual || !seriesSelect.value || seasonSelect.options.length < 2;
    seasonSelect.required = seriesTarget && !manual;
    const episodeReady = seriesTarget && (manual || !!seasonSelect.value);
    episodeNumber.disabled = !episodeReady;
    episodeNumber.required = episodeReady;
    episodeName.disabled = !episodeReady;
    episodeFields.hidden = !episodeReady;
  }

  function clearMovieSuggestions() {
    movieSuggestions.replaceChildren();
    movieSuggestions.hidden = true;
  }

  function showMovieSearchStatus(text, isError = false) {
    movieSearchStatus.hidden = !text;
    movieSearchStatus.textContent = text;
    movieSearchStatus.className = isError ? "muted tmdb-lookup-status error" : "muted tmdb-lookup-status";
  }

  function selectMovie(item) {
    selectedMovie = item;
    movieTitleInput.value = item.title;
    clearMovieSuggestions();
    showMovieSearchStatus("");
    moviePreviewTitle.textContent = item.title;
    moviePreviewYear.textContent = item.release_year ? "(" + item.release_year + ")" : "";
    const overview = String(item.overview || "").trim();
    moviePreviewOverview.textContent = overview.length > 420
      ? overview.slice(0, 417).trimEnd() + "…"
      : overview || "No TMDB description available.";
    moviePoster.hidden = !item.poster_url;
    if (item.poster_url) {
      moviePoster.src = item.poster_url;
      moviePoster.alt = item.title + " afişi";
    } else {
      moviePoster.removeAttribute("src");
      moviePoster.alt = "";
    }
    moviePreview.hidden = false;
  }

  function renderMovieSuggestions(items) {
    movieSuggestions.replaceChildren();
    if (!items.length) {
      movieSuggestions.hidden = true;
      showMovieSearchStatus("No matching TMDB movie found.");
      return;
    }
    for (const item of items) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "tmdb-suggestion";
      button.setAttribute("role", "option");
      const image = document.createElement("img");
      image.alt = "";
      image.loading = "lazy";
      if (item.poster_url) image.src = item.poster_url;
      const text = document.createElement("span");
      const title = document.createElement("strong");
      title.textContent = item.title;
      const secondary = document.createElement("small");
      secondary.textContent = item.release_year || "TMDB movie record";
      text.append(title, secondary);
      button.append(image, text);
      button.addEventListener("click", () => selectMovie(item));
      movieSuggestions.append(button);
    }
    movieSuggestions.hidden = false;
    showMovieSearchStatus("Select a movie to view its poster and synopsis.");
  }

  async function searchMovies(query, sequence) {
    try {
      const response = await fetch("/downloader/movie-suggestions?q=" + encodeURIComponent(query), {
        cache: "no-store", credentials: "same-origin"
      });
      const data = await response.json();
      if (sequence !== movieSearchSequence || movieTitleInput.value.trim() !== query) return;
      if (!response.ok) throw new Error(data.error || "Could not fetch TMDB movie suggestions.");
      renderMovieSuggestions(data.suggestions || []);
    } catch (error) {
      if (sequence !== movieSearchSequence) return;
      clearMovieSuggestions();
      showMovieSearchStatus(error.message, true);
    }
  }

  function resetSelect(select, placeholder) {
    select.replaceChildren(new Option(placeholder, ""));
    select.value = "";
  }

  async function loadSeries() {
    const categoryId = seriesCategory.value;
    resetSelect(seriesSelect, categoryId ? "Loading series…" : "Select a series category first");
    resetSelect(seasonSelect, "Select a series first");
    episodeFields.hidden = true;
    updateFormOptions();
    if (!categoryId) return;
    try {
      const response = await fetch("/downloader/series-options?category_id=" + encodeURIComponent(categoryId), {cache: "no-store"});
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "Could not fetch series.");
      if (seriesCategory.value !== categoryId) return;
      resetSelect(seriesSelect, data.series.length ? "Select a series" : "Bu kategoride dizi yok");
      for (const item of data.series) seriesSelect.add(new Option(item.name, item.id));
      updateFormOptions();
    } catch (error) {
      resetSelect(seriesSelect, "Could not load series");
      showMessage(error.message, true);
    }
  }

  async function loadSeasons() {
    const categoryId = seriesCategory.value;
    const selectedSeries = seriesSelect.value;
    resetSelect(seasonSelect, selectedSeries ? "Loading seasons…" : "Select a series first");
    episodeFields.hidden = true;
    updateFormOptions();
    if (!selectedSeries) return;
    try {
      const params = new URLSearchParams({category_id: categoryId, series_id: selectedSeries});
      const response = await fetch("/downloader/series-options?" + params, {cache: "no-store"});
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "Could not fetch seasons.");
      if (seriesCategory.value !== categoryId || seriesSelect.value !== selectedSeries) return;
      resetSelect(seasonSelect, data.seasons.length ? "Select season" : "Bu dizide sezon yok");
      for (const item of data.seasons) {
        const option = new Option(item.name, item.id);
        option.dataset.nextEpisode = item.next_episode_number;
        seasonSelect.add(option);
      }
      updateFormOptions();
    } catch (error) {
      resetSelect(seasonSelect, "Could not load seasons");
      showMessage(error.message, true);
    }
  }

  function showMessage(text, isError = false) {
    message.hidden = false;
    message.className = isError ? "notice error" : "notice";
    message.textContent = text;
  }
  function formatBytes(bytes) {
    const value = Number(bytes) || 0;
    if (value < 1024) return value + " B";
    const units = ["KB", "MB", "GB", "TB"];
    let amount = value / 1024;
    let unit = 0;
    while (amount >= 1024 && unit < units.length - 1) {
      amount /= 1024;
      unit += 1;
    }
    return amount.toFixed(1) + " " + units[unit];
  }
  function formatEta(seconds) {
    if (seconds == null) return "Calculating";
    const value = Number(seconds);
    if (!Number.isFinite(value) || value < 0) return "Calculating";
    if (value < 60) return value + " sn";
    const minutes = Math.floor(value / 60);
    const rest = value % 60;
    if (minutes < 60) return minutes + " dk " + rest + " sn";
    return Math.floor(minutes / 60) + " sa " + Math.floor((minutes % 60)) + " dk";
  }
  function actionButton(action, label, jobId, extraClass) {
    return '<button type="button" class="button button-light ' + (extraClass || "") +
      '" data-job-action="' + action + '" data-job-id="' + jobId + '">' + label + '</button>';
  }
  function jobActions(job) {
    const actions = [];
    if (job.status === "pending_confirmation") {
      actions.push(actionButton("start", "Approve and start", job.id, "button-primary"));
      actions.push(actionButton("cancel", "Cancel", job.id));
      actions.push(actionButton("delete", "Sil", job.id));
    } else if (job.status === "queued") {
      actions.push(actionButton("start", "Start", job.id, "button-primary"));
      actions.push(actionButton("pause", "Stop", job.id));
      actions.push(actionButton("cancel", "Cancel", job.id));
      actions.push(actionButton("delete", "Sil", job.id));
    } else if (job.status === "downloading") {
      if (job.source_type === "torrent") actions.push('<button type="button" class="button button-light" data-job-report="' + job.id + '">Torrent tanılama</button>');
      if (job.torrent_seeding) actions.push(actionButton("stop_seeding", "Stop sharing", job.id));
      actions.push(actionButton("pause", "Stop", job.id));
      actions.push(actionButton("cancel", "Cancel", job.id));
    } else if (job.status === "paused") {
      actions.push(actionButton("start", "Devam et", job.id, "button-primary"));
      actions.push(actionButton("cancel", "Cancel", job.id));
    } else if (job.status === "cancelling") {
      actions.push('<small>İptal ediliyor…</small>');
    } else if (job.status === "failed" || job.status === "cancelled") {
      actions.push('<button type="button" class="button button-light" data-job-report="' + job.id + '">Hata raporu</button>');
      if (["ddownload", "archive"].includes(job.source_type)) {
        actions.push('<button type="button" class="button button-light" data-archive-password="' + job.id + '">Arşiv şifresi</button>');
      }
      actions.push(actionButton("start", "Yeniden dene", job.id, "button-primary"));
      actions.push(actionButton("delete", "Sil", job.id));
    } else if (job.status === "completed") {
      actions.push(actionButton("delete", "Sil", job.id));
    }
    return '<div class="download-actions">' + actions.join("") + '</div>';
  }
  async function refresh() {
    try {
      const response = await fetch("/downloader/jobs", {cache: "no-store"});
      const data = await response.json();
      if (!response.ok) throw new Error("Kuyruk alınamadı.");
      const active = data.jobs.find(job => job.id === data.active_job);
      if (active) {
        const activeName = active.movie_title
          ? active.movie_title + (active.movie_release_year ? " (" + active.movie_release_year + ")" : "")
          : active.target_type === "series"
            ? [active.series_name, active.season_name, active.episode_name].filter(Boolean).join(" / ")
            : active.file_name || active.url;
        const percent = Math.max(0, Math.min(100, Number(active.progress) || 0));
        const live = document.querySelector("[data-download-live]");
        live.hidden = false;
        live.innerHTML = '<div class="download-live-heading"><strong>Şu an indiriliyor: ' +
          escapeHtml(activeName) + '</strong><span>' + escapeHtml(labels[active.status] || active.status) +
          '</span></div><progress max="100"' + (active.source_type === "hls" && !percent ? "" : ' value="' + percent + '"') + '></progress>' +
          '<div class="download-live-meta"><span>' + (active.source_type === "hls" && !percent ? "Calculating duration" : percent.toFixed(1) + '%') + '</span>' +
          '<span>Hız: ' + escapeHtml(active.speed || "Measuring…") + '</span>' +
          '<span>Kalan: ' + escapeHtml(formatEta(active.eta_seconds)) + '</span>' +
          '<span>İnen: ' + escapeHtml(formatBytes(active.downloaded_bytes)) + '</span></div>';
      } else {
        const live = document.querySelector("[data-download-live]");
        live.hidden = true;
        live.textContent = "";
      }
      // Keep keyboard focus intact during polling.
      if (body.contains(document.activeElement)) return;
      if (!data.jobs.length) {
        body.innerHTML = '<div class="empty-state">Henüz indirme eklenmedi.</div>';
        return;
      }
      body.innerHTML = data.jobs.map(job => {
        const source = job.source_type === "torrent" ? "Torrent" : job.source_type === "hls" ? "HLS" : job.source_type === "ddownload" ? "Ddownload Premium"
          : job.source_type === "archive" ? "RAR / ZIP" : job.source_type === "direct" ? "Direct download" : "YouTube";
        const hierarchy = job.target_type === "series"
          ? [job.category_name, job.series_name, job.season_name,
             job.episode_name ? "Bölüm " + (job.episode_number || "") + " · " + job.episode_name : ""]
              .filter(Boolean).join(" / ")
          : job.category_name;
        const movieTitle = job.movie_title
          ? job.movie_title + (job.movie_release_year ? " (" + job.movie_release_year + ")" : "")
          : "";
        const name = movieTitle || (job.target_type === "series"
          ? [job.series_name, job.season_name, job.episode_name].filter(Boolean).join(" / ")
          : job.file_name || job.url);
        const target = (job.target_type === "series" ? "Dizi" : "Film") +
          (hierarchy ? " · " + hierarchy : "");
        const workerName = job.worker_server_id != null
          ? (job.worker_server_name || "Denge sunucusu")
          : "Main server";
        const workerBadge = ["queued", "downloading", "paused", "cancelling"].includes(job.status)
          ? '<span class="download-job-badge">Sunucu: ' + escapeHtml(workerName) + '</span>'
          : "";
        const percent = Math.max(0, Math.min(100, Number(job.progress) || 0));
        const active = job.status === "downloading" || job.status === "paused";
        const metrics = active
          ? '<span>Hız: ' + escapeHtml(job.speed || "Measuring…") + '</span>' +
            '<span>Kalan: ' + escapeHtml(formatEta(job.eta_seconds)) + '</span>' +
            '<span>İnen: ' + escapeHtml(formatBytes(job.downloaded_bytes)) + '</span>'
          : job.status === "pending_confirmation" ? '<span>Başlatmak için onayını bekliyor</span>'
          : job.status === "queued" ? '<span>İndirme sırasını bekliyor</span>'
          : job.status === "completed" ? '<span>İndirme tamamlandı</span>'
          : "";
        const fileInfo = job.file_name ? escapeHtml(job.file_name)
          : job.status === "pending_confirmation" ? "Download has not started yet" : "File not created yet";
        return '<article class="download-job-row">' +
          '<div class="download-job-top"><span class="download-job-dot" aria-hidden="true" data-status="' + escapeHtml(job.status) + '"></span>' +
          '<strong class="download-job-title" title="' + escapeHtml(name) + '">' +
          escapeHtml(name) + '</strong><span class="download-job-status" data-status="' + escapeHtml(job.status) + '">' +
          escapeHtml(job.torrent_seeding ? "Seeding" : labels[job.status] || job.status) + '</span></div>' +
          '<div class="download-job-progress"><progress aria-label="İndirme ilerlemesi" max="100"' +
          (job.source_type === "hls" && active && !percent ? "" : ' value="' + percent + '"') + '></progress>' +
          '<small>' + (job.status === "pending_confirmation" ? "Onay bekliyor" :
            job.source_type === "hls" && active && !percent ? "Calculating duration" : percent.toFixed(1) + "%") + '</small>' +
          '<span class="download-job-source">' + escapeHtml((job.target_type === "series" ? "Dizi" : "Film") + " · " + source) + '</span></div>' +
          '<div class="download-job-details">' +
          '<p>' + escapeHtml(target) + '</p><div class="download-job-badges">' +
          (job.source_type === "youtube" ? '<span class="download-job-badge">' +
            escapeHtml(qualityLabels[job.quality] || job.quality) + '</span>' : '') + workerBadge + '</div>' +
          '<p>' + fileInfo + '</p>' + (metrics ? '<div class="download-job-metrics">' + metrics + '</div>' : '') +
          (job.error ? '<p class="download-job-error">' + escapeHtml(job.error) + '</p>' : '') +
          jobActions(job) + '</div></article>';
      }).join("");
    } catch (error) {
      if (!body.contains(document.activeElement)) body.innerHTML = '<div class="empty-state">İndirme durumu alınamadı.</div>';
    }
  }
  document.querySelector("[data-torrent-stop]").addEventListener("change", updateFormOptions);
  document.querySelector("[data-torrent-file]").addEventListener("change", updateFormOptions);
  sourceSelect.addEventListener("change", () => {
    dlcSelection = "";
    if (sourceSelect.value !== "torrent") document.querySelector("[data-torrent-file]").value = "";
    const url = form.elements.url;
    url.placeholder = sourceSelect.value === "youtube"
      ? "https://www.youtube.com/watch?v=..."
      : sourceSelect.value === "hls" ? "https://site.com/video.m3u8"
      : sourceSelect.value === "torrent" ? "magnet:?xt=urn:btih:... veya https://site.com/file.torrent" : "https://site.com/video.mp4";
    updateFormOptions();
  });
  targetSelect.addEventListener("change", () => {
    updateFormOptions();
    if (targetSelect.value !== "movie") clearMovieSuggestions();
  });
  movieTitleInput.addEventListener("input", () => {
    selectedMovie = null;
    moviePreview.hidden = true;
    clearMovieSuggestions();
    const query = movieTitleInput.value.trim();
    const sequence = ++movieSearchSequence;
    window.clearTimeout(movieSearchTimer);
    if (query.length < 2) {
      showMovieSearchStatus(query ? "Enter at least two letters." : "");
      return;
    }
    showMovieSearchStatus("Searching TMDB…");
    movieSearchTimer = window.setTimeout(() => searchMovies(query, sequence), 350);
  });
  document.addEventListener("click", event => {
    if (!event.target.closest(".tmdb-movie-search")) clearMovieSuggestions();
  });
  manualSeries.addEventListener("change", updateFormOptions);
  seriesCategory.addEventListener("change", loadSeries);
  seriesSelect.addEventListener("change", loadSeasons);
  seasonSelect.addEventListener("change", () => {
    const option = seasonSelect.options[seasonSelect.selectedIndex];
    const nextNumber = Number(option.dataset.nextEpisode || 1);
    episodeNumber.value = String(nextNumber);
    episodeName.value = "";
    episodeFields.hidden = !seasonSelect.value;
    updateFormOptions();
  });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (sourceSelect.value === "m3u") return;
    message.hidden = false;
    message.className = "notice";
    message.textContent = "Adding to download queue…";
    const categorySelect = document.querySelector('[data-category-select="' + targetSelect.value + '"]');
    const payload = {
      url: form.elements.url.value.trim(),
      source_type: sourceSelect.value,
      audio_url: form.elements.audio_url.value.trim(),
      archive_password: form.elements.archive_password.value,
      dlc_selection: dlcSelection,
      target_type: targetSelect.value,
      category_id: categorySelect.value,
      quality: qualitySelect.value,
      requested_server_id: serverSelect.value
    };
    if (sourceSelect.value === "torrent") {
      payload.torrent_seed_minutes = document.querySelector("[data-torrent-stop]").checked ? 0 : Number(document.querySelector("#torrent-minutes").value);
    }
    if (form.dataset.playlistItemId) payload.playlist_item_id = form.dataset.playlistItemId;
    if (targetSelect.value === "movie") {
      payload.movie_title = movieTitleInput.value.trim();
      if (selectedMovie) payload.tmdb_id = selectedMovie.tmdb_id;
    }
    if (targetSelect.value === "series") {
      if (manualSeries.checked) {
        payload.manual_series = {name: manualName.value.trim(), season_number: manualSeason.value};
      } else {
        payload.series_id = seriesSelect.value;
        payload.season_id = seasonSelect.value;
      }
      payload.episode_number = episodeNumber.value;
      payload.episode_name = episodeName.value.trim();
    }
    try {
      const torrentFile = document.querySelector("[data-torrent-file]").files[0];
      let body = JSON.stringify(payload);
      const headers = {"Content-Type": "application/json", "X-CSRFToken": csrf};
      if (sourceSelect.value === "torrent" && torrentFile) {
        if (torrentFile.size > 8 * 1024 * 1024) throw new Error("Torrent file exceeds the 8 MB limit.");
        body = new FormData();
        body.append("payload", JSON.stringify(payload));
        body.append("torrent_file", torrentFile);
        delete headers["Content-Type"];
      }
      const response = await fetch("/downloader/jobs", {method: "POST", headers, body});
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || "Could not add download.");
      message.className = "notice success";
      message.textContent = "Download awaiting approval. Select “Approve and start” in the queue.";
      form.elements.url.value = "";
      document.querySelector("[data-torrent-file]").value = "";
      updateFormOptions();
      dlcSelection = "";
      form.elements.archive_password.value = "";
      refresh();
    } catch (error) {
      message.className = "notice error";
      message.textContent = error.message;
    }
  });
  body.addEventListener("click", async event => {
    const passwordButton = event.target.closest("[data-archive-password]");
    if (passwordButton) {
      passwordJob = passwordButton.dataset.archivePassword;
      passwordForm.reset();
      passwordDialog.showModal();
      return;
    }
    const reportButton = event.target.closest("[data-job-report]");
    if (reportButton) {
      const id = reportButton.dataset.jobReport;
      const dialog = document.querySelector("[data-download-report-dialog]");
      const errorText = document.querySelector("[data-report-error]");
      const reportText = document.querySelector("[data-report-content]");
      errorText.textContent = "";
      reportText.textContent = "Loading report…";
      dialog.showModal();
      try {
        const response = await fetch("/downloader/jobs/" + encodeURIComponent(id) + "/report", {cache: "no-store"});
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || "Could not fetch error report.");
        errorText.textContent = result.error || "";
        reportText.textContent = result.report || "Error report not found.";
      } catch (error) {
        reportText.textContent = error.message;
      }
      return;
    }
    const button = event.target.closest("[data-job-action]");
    if (!button) return;
    const action = button.dataset.jobAction;
    const id = button.dataset.jobId;
    if (action === "start" && button.textContent.includes("Onayla") &&
        !window.confirm("Approve and start this download?")) return;
    if (action === "delete" && !window.confirm("Delete this queue entry? The completed media file will be retained.")) return;
    if (action === "cancel" && !window.confirm("Bu indirme iptal edilsin mi?")) return;
    button.disabled = true;
    try {
      const response = await fetch("/downloader/jobs/" + encodeURIComponent(id) + "/action", {
        method: "POST",
        headers: {"Content-Type": "application/json", "X-CSRFToken": csrf},
        body: JSON.stringify({action})
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || "Could not complete queue action.");
      if (message) {
        message.hidden = false;
        message.className = "notice success";
        message.textContent = action === "pause" ? "Download stopped."
          : action === "start" ? "Download started or resumed."
          : action === "stop_seeding" ? "Stop seeding requested."
          : action === "cancel" ? "Cancellation requested."
          : "Queue entry deleted; media file retained.";
      }
      await refresh();
    } catch (error) {
      if (message) {
        message.hidden = false;
        message.className = "notice error";
        message.textContent = error.message;
      }
    } finally {
      button.disabled = false;
    }
  });
  let passwordJob = null;
  const passwordDialog = document.querySelector("[data-archive-password-dialog]");
  const passwordForm = document.querySelector("[data-archive-password-form]");
  document.querySelector("[data-archive-password-close]").addEventListener("click", () => passwordDialog.close());
  passwordForm.addEventListener("submit", async event => {
    event.preventDefault();
    try {
      const response = await fetch("/downloader/jobs/" + encodeURIComponent(passwordJob) + "/archive-password", {
        method: "POST", headers: {"Content-Type": "application/json", "X-CSRFToken": csrf},
        body: JSON.stringify({password: passwordForm.elements.password.value})
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error);
      passwordForm.reset();
      passwordDialog.close();
      showMessage("Archive password saved.");
    } catch (error) { showMessage(error.message || "Could not save password.", true); }
  });
  document.querySelector("[data-report-close]").addEventListener("click", () => {
    document.querySelector("[data-download-report-dialog]").close();
  });
  const clearButton = document.querySelector("[data-download-clear]");
  const clearStatus = document.querySelector("[data-download-clear-status]");
  clearButton.addEventListener("click", async () => {
    if (!window.confirm("Bekleyen ve biten kuyruk kayıtları silinsin mi? Aktif ve duraklatılmış işler ile medya dosyaları korunur.")) return;
    clearButton.disabled = true;
    try {
      const response = await fetch("/downloader/jobs/clear", {
        method: "POST", headers: {"Content-Type": "application/json", "X-CSRFToken": csrf},
        body: JSON.stringify({})
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || "Kuyruk temizlenemedi.");
      clearStatus.className = "notice success";
      clearStatus.textContent = result.deleted + " kuyruk kaydı temizlendi.";
      await refresh();
    } catch (error) {
      clearStatus.className = "notice error";
      clearStatus.textContent = error.message || "Kuyruk temizlenemedi.";
    } finally {
      clearStatus.hidden = false;
      clearButton.disabled = false;
    }
  });
  document.querySelector("[data-download-refresh]").addEventListener("click", refresh);
  updateFormOptions();
  refresh();
  setInterval(refresh, 3000);
})();



