// web/js/story_media.js — Press Photos & Source Attachments Tab for Story View

import { api } from "./api.js";
import { el, formatBytes } from "./dom.js";

export function buildStoryMediaTab({ photos, sourceDocs, onOpenLightbox }, banners) {
  const wrap = el("div", { className: "media-container" }, ...banners);

  // Photos section
  const photoHeader = el("h3", { textContent: `Press Photos (${photos.length})` });
  if (photos.length === 0) {
    wrap.append(
      el(
        "div",
        { className: "editorial-section" },
        photoHeader,
        el("p", { className: "field-hint", textContent: "No qualifying press photos attached to this story." })
      )
    );
  } else {
    const grid = el("div", { className: "photo-grid" });
    for (const p of photos) {
      const url = api.blobUrl(p.sha256);
      const dims = p.width_px && p.height_px ? `${p.width_px}x${p.height_px}` : "";
      const meta = [dims, formatBytes(p.size_bytes), p.rescued_from ? "Rescued" : ""]
        .filter(Boolean)
        .join(" · ");

      const img = el("img", { src: url, alt: p.original_filename });
      const thumbBtn = el(
        "button",
        {
          className: "photo-thumb-btn",
          type: "button",
          onClick: () => onOpenLightbox({ url, caption: `${p.original_filename} (${meta})` }),
        },
        img
      );
      grid.append(
        el(
          "div",
          { className: "photo-tile" },
          thumbBtn,
          el(
            "div",
            { className: "photo-info" },
            el(
              "div",
              { style: "min-width:0" },
              el("div", { className: "photo-name", textContent: p.original_filename }),
              el("div", { className: "photo-sub", textContent: meta })
            ),
            el("a", {
              className: "btn btn-secondary btn-sm",
              href: url,
              download: p.original_filename,
              textContent: "Save",
            })
          )
        )
      );
    }
    wrap.append(el("div", { className: "editorial-section" }, photoHeader, grid));
  }

  // Source files section
  const srcList = el("div", { className: "source-files-list" });
  if (sourceDocs.length === 0) {
    srcList.append(
      el(
        "div",
        { className: "source-file-row" },
        el("span", { className: "field-hint", textContent: "Email body only (no document attachments)." })
      )
    );
  } else {
    for (const d of sourceDocs) {
      srcList.append(
        el(
          "div",
          { className: "source-file-row" },
          el(
            "div",
            {},
            el("div", { textContent: d.original_filename }),
            el("div", { className: "field-hint", textContent: formatBytes(d.size_bytes) })
          ),
          el("a", {
            className: "btn btn-secondary btn-sm",
            href: api.blobUrl(d.sha256),
            download: d.original_filename,
            textContent: "Download",
          })
        )
      );
    }
  }
  wrap.append(
    el(
      "div",
      { className: "editorial-section" },
      el("h3", { textContent: `Source Documents (${sourceDocs.length})` }),
      srcList
    )
  );

  return wrap;
}
