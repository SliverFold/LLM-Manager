/* LLM Manager — screenshot gallery (GitHub Pages front page).
 *
 * Reads docs/screenshots/manifest.json (regenerated from the screenshot
 * subfolders by scripts/screenshot-manifest.py) and builds one carousel
 * per gallery: side arrows to scroll through every shot, a thumbnail
 * strip, a counter, and a lightbox for the enlarged view.
 */
(function () {
  'use strict';

  /* ---------- lightbox ---------- */

  const lightbox = document.getElementById('lightbox');
  const lightboxImg = lightbox.querySelector('img');
  const lightboxClose = lightbox.querySelector('.lightbox-close');
  let lightboxImages = [];
  let lightboxIndex = 0;

  function openLightbox(images, index) {
    lightboxImages = images;
    lightboxIndex = index;
    showLightboxImage();
    lightbox.hidden = false;
    document.body.classList.add('no-scroll');
    lightboxClose.focus();
  }

  function showLightboxImage() {
    lightboxImg.src = lightboxImages[lightboxIndex];
    lightboxImg.alt = 'Screenshot ' + (lightboxIndex + 1) + ' of ' + lightboxImages.length + ' (enlarged)';
  }

  function closeLightbox() {
    lightbox.hidden = true;
    document.body.classList.remove('no-scroll');
  }

  lightboxClose.addEventListener('click', closeLightbox);
  lightbox.addEventListener('click', function (e) {
    if (e.target === lightbox) closeLightbox();
  });
  document.addEventListener('keydown', function (e) {
    if (lightbox.hidden || lightboxImages.length === 0) return;
    if (e.key === 'Escape') {
      closeLightbox();
    } else if (e.key === 'ArrowRight') {
      lightboxIndex = (lightboxIndex + 1) % lightboxImages.length;
      showLightboxImage();
    } else if (e.key === 'ArrowLeft') {
      lightboxIndex = (lightboxIndex - 1 + lightboxImages.length) % lightboxImages.length;
      showLightboxImage();
    }
  });

  /* ---------- gallery builder ---------- */

  const SVG_PREV = '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="m15 18-6-6 6-6"/></svg>';
  const SVG_NEXT = '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="m9 18 6-6-6-6"/></svg>';
  const SVG_ENLARGE = '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 3h6v6"/><path d="M9 21H3V15"/><path d="M21 3 14 10"/><path d="M3 21l7-7"/></svg>';

  function buildGallery(el, images, title) {
    el.innerHTML =
      '<h3 class="gallery-title">' + title + '</h3>' +
      (images.length === 0
        ? '<p class="gallery-empty">No screenshots in this folder yet.</p>'
        : '<div class="carousel">' +
            '<button class="arrow arrow-prev" type="button" aria-label="Previous screenshot">' + SVG_PREV + '</button>' +
            '<img class="carousel-img" alt="" loading="lazy">' +
            '<button class="arrow arrow-next" type="button" aria-label="Next screenshot">' + SVG_NEXT + '</button>' +
            '<button class="enlarge" type="button" aria-label="Enlarge screenshot">' + SVG_ENLARGE + '</button>' +
            '<span class="counter"></span>' +
          '</div>' +
          '<div class="thumbs"></div>');

    if (images.length === 0) return;

    let index = 0;
    const img = el.querySelector('.carousel-img');
    const counter = el.querySelector('.counter');
    const thumbsWrap = el.querySelector('.thumbs');

    images.forEach(function (src, i) {
      const t = document.createElement('img');
      t.className = 'thumb';
      t.src = src;
      t.alt = title + ' ' + (i + 1);
      t.loading = 'lazy';
      t.addEventListener('click', function () {
        index = i;
        render();
      });
      thumbsWrap.appendChild(t);
    });

    function render() {
      img.src = images[index];
      img.alt = title + ' screenshot ' + (index + 1);
      counter.textContent = (index + 1) + '/' + images.length;
      el.querySelectorAll('.thumb').forEach(function (t, i) {
        t.classList.toggle('active', i === index);
      });
    }

    const goPrev = function () {
      index = (index - 1 + images.length) % images.length;
      render();
    };
    const goNext = function () {
      index = (index + 1) % images.length;
      render();
    };

    el.querySelector('.arrow-prev').addEventListener('click', goPrev);
    el.querySelector('.arrow-next').addEventListener('click', goNext);
    img.addEventListener('click', goNext);
    el.querySelector('.enlarge').addEventListener('click', function () {
      openLightbox(images, index);
    });

    render();
  }

  /* ---------- init ---------- */

  (async function () {
    let manifest = {};
    try {
      const res = await fetch('docs/screenshots/manifest.json', { cache: 'no-cache' });
      if (res.ok) manifest = await res.json();
    } catch (err) {
      // manifest unreachable (e.g. page opened from disk) — galleries show empty
    }

    document.querySelectorAll('.gallery').forEach(function (el) {
      const category = el.dataset.category;
      const title = el.dataset.title;
      const files = manifest[category] || [];
      const images = files.map(function (f) {
        return 'docs/screenshots/' + category + '/' + f;
      });
      buildGallery(el, images, title);
    });
  })();
})();
