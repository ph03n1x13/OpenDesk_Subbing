// web/js/story_banners.js — Contextual Status & Same-Event Banners for Story View

import { api } from "./api.js";
import { el } from "./dom.js";

export function buildStoryBanners({
  story,
  relatedStories,
  onSelectStory,
  onStoryUpdated,
  onRefreshAll,
  onToast,
  getSalvageText,
  setSalvageText,
  onCompare,
  runReedit,
}) {
  const nodes = [];

  // RELATED story context banner (links back to primary story + allows promoting directly)
  if (story.status === "RELATED") {
    const parent = story.parent_story;
    const openParentBtn =
      parent && onSelectStory
        ? el("button", {
            className: "btn btn-secondary btn-sm",
            type: "button",
            textContent: `Open ${parent.id}`,
            onClick: () => onSelectStory(parent.id, parent.status),
          })
        : null;
    const promoteSelfBtn = el("button", {
      className: "btn btn-primary btn-sm",
      type: "button",
      textContent: "Promote to Queue",
      onClick: async () => {
        promoteSelfBtn.disabled = true;
        try {
          const updated = await api.patchStory(story.id, {
            status: "QUEUED",
            expected_revision: story.revision,
          });
          onToast(`Promoted ${story.id} to edit queue.`);
          onStoryUpdated(updated);
          onRefreshAll();
        } catch (err) {
          onToast(err.message);
          if (promoteSelfBtn.isConnected) promoteSelfBtn.disabled = false;
        }
      },
    });
    nodes.push(
      el(
        "div",
        { className: "banner banner-caution" },
        el(
          "div",
          { className: "banner-row" },
          el(
            "div",
            {},
            el(
              "div",
              { className: "banner-title-row" },
              el("span", { className: "dot dot-caution" }),
              el("div", {
                className: "banner-title",
                textContent: parent
                  ? `Related same-event PR linked to ${parent.id}`
                  : "Related same-event PR (parked for comparison)",
              })
            ),
            el("div", {
              className: "banner-detail",
              textContent:
                (parent ? `Primary story: ${parent.headline || parent.subject}. ` : "") +
                (story.quarantine_reason || "Compare angles before promoting to the edit queue."),
            })
          ),
          el("div", { className: "banner-actions" }, openParentBtn, promoteSelfBtn)
        )
      )
    );
  }

  // Related same-event PRs banner
  if (relatedStories.length > 0) {
    for (const rel of relatedStories) {
      const compareBtn = el("button", {
        className: "btn btn-secondary btn-sm",
        type: "button",
        textContent: "Compare side-by-side",
        onClick: () => onCompare(rel.id),
      });
      const promoteBtn = el("button", {
        className: "btn btn-ghost btn-sm",
        type: "button",
        textContent: "Promote to Queue",
        onClick: async () => {
          try {
            await api.patchStory(rel.id, {
              status: "QUEUED",
              ...(rel.revision ? { expected_revision: rel.revision } : {}),
            });
            onToast(`Promoted ${rel.id} to edit queue.`);
            onRefreshAll();
          } catch (err) {
            onToast(err.message);
          }
        },
      });
      nodes.push(
        el(
          "div",
          { className: "banner banner-caution" },
          el(
            "div",
            { className: "banner-row" },
            el(
              "div",
              {},
              el(
                "div",
                { className: "banner-title-row" },
                el("span", { className: "dot dot-caution" }),
                el("div", {
                  className: "banner-title",
                  textContent: `Related same-event PR arrived (${rel.id})`,
                })
              ),
              el("div", {
                className: "banner-detail",
                textContent: `${rel.primary_filename || rel.subject} from ${rel.sender} — ${rel.quarantine_reason || "Review before publishing."}`,
              })
            ),
            el("div", { className: "banner-actions" }, compareBtn, promoteBtn)
          )
        )
      );
    }
  }

  // NEEDS_CHECK salvage banner
  if (story.status === "NEEDS_CHECK") {
    const pasteArea = el("textarea", {
      className: "textarea",
      rows: 5,
      "aria-label": "Recovered press release text",
      placeholder: "Paste clean Unicode text recovered from the Bijoy file or scanned PDF...",
    });
    pasteArea.value = getSalvageText();
    pasteArea.addEventListener("input", () => {
      setSalvageText(pasteArea.value);
    });
    const salvageBtn = el("button", {
      className: "btn btn-primary btn-sm",
      type: "button",
      textContent: "Save Text & Queue for Editing",
      onClick: async () => {
        const text = getSalvageText().trim();
        if (text.split(/\s+/).filter(Boolean).length < 15) {
          onToast("Paste at least 15 words of readable press release text.");
          return;
        }
        salvageBtn.disabled = true;
        try {
          const updated = await api.patchStory(story.id, {
            raw_text: text,
            status: "QUEUED",
            expected_revision: story.revision,
          });
          setSalvageText("");
          onToast("Recovered text saved and queued for editing.");
          onStoryUpdated(updated);
          onRefreshAll();
        } catch (err) {
          onToast(err.message);
        } finally {
          if (salvageBtn.isConnected) salvageBtn.disabled = false;
        }
      },
    });
    nodes.push(
      el(
        "div",
        { className: "banner banner-issue" },
        el(
          "div",
          { className: "banner-title-row" },
          el("span", { className: "dot dot-warn" }),
          el("div", { className: "banner-title", textContent: "Human check required" })
        ),
        el("div", {
          className: "banner-detail",
          textContent: story.quarantine_reason || "Document could not be extracted automatically.",
        }),
        pasteArea,
        el("div", { className: "banner-actions" }, salvageBtn)
      )
    );
  }

  // QUEUED banner
  if (story.status === "QUEUED") {
    const editNowBtn = el("button", {
      className: "btn btn-primary btn-sm",
      type: "button",
      textContent: "Edit This Now",
      onClick: () => runReedit("", editNowBtn),
    });
    nodes.push(
      el(
        "div",
        { className: "banner" },
        el(
          "div",
          { className: "banner-row" },
          el(
            "div",
            {},
            el("div", { className: "banner-title", textContent: "Queued for next batch edit" }),
            el("div", {
              className: "field-hint",
              textContent: `${story.word_count} words extracted from ${story.primary_filename || "email"}. Will be edited automatically on the next batch trigger, or edit immediately.`,
            })
          ),
          el("div", { className: "banner-actions" }, editNowBtn)
        )
      )
    );
  }

  return nodes;
}
