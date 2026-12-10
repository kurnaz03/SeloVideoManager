(() => {
  const form = document.querySelector("[data-download-form]");
  const body = document.querySelector("[data-download-jobs]");
  const message = document.querySelector("[data-download-message]");
  const sourceSelect = document.querySelector("[data-download-source]");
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
  const escapeHtml = value => String(value).replace(/[&<>"']/g, char => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  })[char]);
  const labels = {
    queued: "Sırada", downloading: "İndiriliyor", completed: "Tamamlandı", failed: "Hata"
  };
  const qualityLabels = {
    best: "En yüksek", "1080": "1920×1080", "720": "1280×720", "480": "854×480"
  };
  function updateFormOptions() {
    const source = sourceSelect.value;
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
    seriesSelect.disabled = !seriesTarget || !seriesCategory.value || seriesSelect.options.length < 2;
    seriesSelect.required = seriesTarget;
    seasonSelect.disabled = !seriesTarget || !seriesSelect.value || seasonSelect.options.length < 2;
    seasonSelect.required = seriesTarget;
    episodeNumber.disabled = !seriesTarget || !seasonSelect.value;
    episodeNumber.required = seriesTarget;
    episodeName.disabled = !seriesTarget || !seasonSelect.value;
    episodeFields.hidden = !seriesTarget || !seasonSelect.value;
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
      : overview || "TMDB açıklaması bulunmuyor.";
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
      showMovieSearchStatus("TMDB’de eşleşen film bulunamadı.");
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
      secondary.textContent = item.release_year || "TMDB film kaydı";
      text.append(title, secondary);
      button.append(image, text);
      button.addEventListener("click", () => selectMovie(item));
      movieSuggestions.append(button);
    }
    movieSuggestions.hidden = false;
    showMovieSearchStatus("Bir filmi seçerek afişi ve kısa açıklamasını görüntüleyin.");
  }

  async function searchMovies(query, sequence) {
    try {
      const response = await fetch("/downloader/movie-suggestions?q=" + encodeURIComponent(query), {
        cache: "no-store", credentials: "same-origin"
      });
      const data = await response.json();
      if (sequence !== movieSearchSequence || movieTitleInput.value.trim() !== query) return;
      if (!response.ok) throw new Error(data.error || "TMDB film önerileri alınamadı.");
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
    resetSelect(seriesSelect, categoryId ? "Diziler yükleniyor…" : "Önce dizi kategorisi seçin");
    resetSelect(seasonSelect, "Önce dizi seçin");
    episodeFields.hidden = true;
    updateFormOptions();
    if (!categoryId) return;
    try {
      const response = await fetch("/downloader/series-options?category_id=" + encodeURIComponent(categoryId), {cache: "no-store"});
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "Diziler alınamadı.");
      if (seriesCategory.value !== categoryId) return;
      resetSelect(seriesSelect, data.series.length ? "Dizi seçin" : "Bu kategoride dizi yok");
      for (const item of data.series) seriesSelect.add(new Option(item.name, item.id));
      updateFormOptions();
    } catch (error) {
      resetSelect(seriesSelect, "Diziler yüklenemedi");
      showMessage(error.message, true);
    }
  }

  async function loadSeasons() {
    const categoryId = seriesCategory.value;
    const selectedSeries = seriesSelect.value;
    resetSelect(seasonSelect, selectedSeries ? "Sezonlar yükleniyor…" : "Önce dizi seçin");
    episodeFields.hidden = true;
    updateFormOptions();
    if (!selectedSeries) return;
    try {
      const params = new URLSearchParams({category_id: categoryId, series_id: selectedSeries});
      const response = await fetch("/downloader/series-options?" + params, {cache: "no-store"});
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "Sezonlar alınamadı.");
      if (seriesCategory.value !== categoryId || seriesSelect.value !== selectedSeries) return;
      resetSelect(seasonSelect, data.seasons.length ? "Sezon seçin" : "Bu dizide sezon yok");
      for (const item of data.seasons) {
        const option = new Option(item.name, item.id);
        option.dataset.nextEpisode = item.next_episode_number;
        seasonSelect.add(option);
      }
      updateFormOptions();
    } catch (error) {
      resetSelect(seasonSelect, "Sezonlar yüklenemedi");
      showMessage(error.message, true);
    }
  }

  function showMessage(text, isError = false) {
    message.hidden = false;
    message.className = isError ? "notice error" : "notice";
    message.textContent = text;
  }
  async function refresh() {
    try {
      const response = await fetch("/downloader/jobs", {cache: "no-store"});
      const data = await response.json();
      if (!response.ok) throw new Error("Kuyruk alınamadı.");
      if (!data.jobs.length) {
        body.innerHTML = '<tr><td colspan="7" class="empty-state">Henüz indirme eklenmedi.</td></tr>';
        return;
      }
      body.innerHTML = data.jobs.map(job => {
        const name = job.file_name || job.url;
        const percent = Math.max(0, Math.min(100, Number(job.progress) || 0));
        const source = job.source_type === "direct" ? "Doğrudan" : "YouTube";
        const hierarchy = job.target_type === "series"
          ? [job.category_name, job.series_name, job.season_name,
             job.episode_name ? "Bölüm " + (job.episode_number || "") + " · " + job.episode_name : ""]
              .filter(Boolean).join(" / ")
          : job.category_name;
        const movieTitle = job.movie_title
          ? job.movie_title + (job.movie_release_year ? " (" + job.movie_release_year + ")" : "")
          : "";
        const target = (job.target_type === "series" ? "Dizi" : "Film") +
          (job.target_type === "movie" && movieTitle
            ? " · " + movieTitle + (hierarchy ? " / " + hierarchy : "")
            : hierarchy ? " · " + hierarchy : "");
        return '<tr><td class="download-name">' + escapeHtml(name) +
          (job.error ? '<small class="error">' + escapeHtml(job.error) + '</small>' : '') +
          '</td><td>' + source + '</td><td>' + escapeHtml(target) +
          '</td><td>' + escapeHtml(qualityLabels[job.quality] || job.quality) +
          '</td><td>' + escapeHtml(labels[job.status] || job.status) +
          '</td><td class="download-progress"><progress max="100" value="' + percent + '"></progress><small>' +
          percent.toFixed(1) + '%</small></td><td>' +
          (job.file_name ? escapeHtml(job.file_name) : '—') + '</td></tr>';
      }).join("");
    } catch (error) {
      body.innerHTML = '<tr><td colspan="7" class="empty-state">İndirme durumu alınamadı.</td></tr>';
    }
  }
  sourceSelect.addEventListener("change", () => {
    const url = form.elements.url;
    url.placeholder = sourceSelect.value === "youtube"
      ? "https://www.youtube.com/watch?v=..."
      : "https://site.com/video.mp4";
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
      showMovieSearchStatus(query ? "En az iki harf yazın." : "");
      return;
    }
    showMovieSearchStatus("TMDB’de aranıyor…");
    movieSearchTimer = window.setTimeout(() => searchMovies(query, sequence), 350);
  });
  document.addEventListener("click", event => {
    if (!event.target.closest(".tmdb-movie-search")) clearMovieSuggestions();
  });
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
    message.hidden = false;
    message.className = "notice";
    message.textContent = "İndirme kuyruğa ekleniyor…";
    const categorySelect = document.querySelector('[data-category-select="' + targetSelect.value + '"]');
    const payload = {
      url: form.elements.url.value.trim(),
      source_type: sourceSelect.value,
      target_type: targetSelect.value,
      category_id: categorySelect.value,
      quality: qualitySelect.value
    };
    if (targetSelect.value === "movie") {
      if (!selectedMovie) {
        message.className = "notice error";
        message.textContent = "Devam etmek için film adını yazıp TMDB önerilerinden bir kayıt seçin.";
        movieTitleInput.focus();
        return;
      }
      payload.tmdb_id = selectedMovie.tmdb_id;
    }
    if (targetSelect.value === "series") {
      payload.series_id = seriesSelect.value;
      payload.season_id = seasonSelect.value;
      payload.episode_number = episodeNumber.value;
      payload.episode_name = episodeName.value.trim();
    }
    try {
      const response = await fetch("/downloader/jobs", {
        method: "POST",
        headers: {"Content-Type": "application/json", "X-CSRFToken": csrf},
        body: JSON.stringify(payload)
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || "İndirme eklenemedi.");
      message.className = "notice success";
      message.textContent = "İndirme kuyruğa eklendi. Önceki işler tamamlanınca başlayacak.";
      form.elements.url.value = "";
      refresh();
    } catch (error) {
      message.className = "notice error";
      message.textContent = error.message;
    }
  });
  document.querySelector("[data-download-refresh]").addEventListener("click", refresh);
  updateFormOptions();
  refresh();
  setInterval(refresh, 3000);
})();
