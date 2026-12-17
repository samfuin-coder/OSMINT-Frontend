"""Report HTML enhancer injecting per-row Google Search AI Mode (udm=50) Fact-Check buttons."""

from __future__ import annotations

import re

_WIDGET_MARKER = "osmint-fact-check-script"

_FACT_CHECK_SNIPPET = r"""
<style id="osmint-fact-check-style">
  .osmint-fc-wrap {
    margin-top: 6px;
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }
  .osmint-fc-btn {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    padding: 3px 9px;
    border-radius: 5px;
    border: 1px solid rgba(56, 189, 248, 0.45);
    background: rgba(14, 165, 233, 0.14);
    color: #7dd3fc !important;
    font-size: 11px;
    font-weight: 700;
    font-family: system-ui, -apple-system, sans-serif;
    text-decoration: none !important;
    cursor: pointer;
    line-height: 1.3;
    white-space: nowrap;
    transition: background 0.15s, border-color 0.15s, color 0.15s;
  }
  .osmint-fc-btn:hover {
    background: #0284c7;
    border-color: #38bdf8;
    color: #ffffff !important;
  }
  .osmint-fc-inline {
    margin-left: 8px;
    vertical-align: middle;
  }
</style>
<script id="osmint-fact-check-script">
(function () {
  if (window.__osmintFactCheckInit) return;
  window.__osmintFactCheckInit = true;

  function cleanText(val) {
    return String(val || "").replace(/\s+/g, " ").trim();
  }

  function truncateText(val, maxLen) {
    var s = cleanText(val);
    if (s.length <= maxLen) return s;
    var cut = s.slice(0, Math.max(0, maxLen - 3));
    var sp = cut.lastIndexOf(" ");
    if (sp > maxLen * 0.5) cut = cut.slice(0, sp);
    return cut.trim() + "...";
  }

  function buildFactCheckQuery(fields) {
    var date = truncateText(fields.date, 40);
    var src = truncateText(fields.src, 180);
    var claim = truncateText(fields.claim, 360);
    var desc = truncateText(fields.description, 650);
    var parts = [date, src, claim, desc].filter(Boolean);
    var body = truncateText(parts.join(" | "), 1300);
    return (body ? body + " " : "") + "please fact check";
  }

  function createFactCheckBtn(fields, extraClass) {
    var query = buildFactCheckQuery(fields);
    var a = document.createElement("a");
    a.className = "osmint-fc-btn" + (extraClass ? " " + extraClass : "");
    a.href = "https://www.google.com/search?udm=50&q=" + encodeURIComponent(query);
    a.target = "_blank";
    a.rel = "noopener";
    a.textContent = "Fact-Check";
    a.title = query;
    return a;
  }

  function appendInContainer(parentEl, btn) {
    if (!parentEl || parentEl.querySelector(".osmint-fc-btn")) return;
    var wrap = document.createElement("div");
    wrap.className = "osmint-fc-wrap";
    wrap.appendChild(btn);
    parentEl.appendChild(wrap);
  }

  // 1. Macro Market Calls (.analyst-card table rows)
  document.querySelectorAll(".analyst-card").forEach(function (card) {
    var analystName = cleanText(card.querySelector(".analyst-name") && card.querySelector(".analyst-name").textContent);
    card.querySelectorAll("tbody tr").forEach(function (tr) {
      var cells = tr.cells;
      if (!cells || cells.length < 7) return;
      var asset = cleanText(cells[1].textContent);
      var stance = cleanText(cells[2].textContent);
      var target = cleanText(cells[3].textContent);
      var horizon = cleanText(cells[4].textContent);
      var date = cleanText(cells[5].textContent);
      var srcCell = cells[6];
      var thesisEl = srcCell.querySelector(".thesis-text");
      var srcLink = srcCell.querySelector("a.source-link");
      var desc = thesisEl ? cleanText(thesisEl.textContent) : cleanText(srcCell.textContent);
      var srcLabel = srcLink ? cleanText(srcLink.textContent).replace(/^▶\s*/, "") : "";
      var src = [analystName, srcLabel].filter(Boolean).join(" — ");
      var claimParts = [asset, stance];
      if (target && target.toLowerCase() !== "not stated") claimParts.push("Target: " + target);
      if (horizon && horizon.toLowerCase() !== "not stated") claimParts.push("Horizon: " + horizon);

      var linkBox = srcLink && srcLink.parentElement ? srcLink.parentElement : srcCell;
      if (linkBox && !linkBox.querySelector(".osmint-fc-btn")) {
        var btn = createFactCheckBtn({
          date: date,
          src: src,
          claim: claimParts.filter(Boolean).join(" | "),
          description: desc
        }, "osmint-fc-inline");
        linkBox.appendChild(btn);
      }
    });
  });

  // 2A. GeoPol Market Impacts table (#market-impacts)
  var miSection = document.getElementById("market-impacts");
  if (miSection) {
    miSection.querySelectorAll("tbody tr").forEach(function (tr) {
      var cells = tr.cells;
      if (!cells || cells.length < 6) return;
      var dateDiv = cells[0].querySelector("div");
      var date = dateDiv ? cleanText(dateDiv.textContent) : cleanText(cells[0].textContent);
      var analyst = cleanText(cells[1].textContent);
      var regionFocus = cleanText(cells[2].textContent);
      var hypothesis = cleanText(cells[3].textContent);
      var impact = cleanText(cells[4].textContent);
      var srcCell = cells[5];
      var srcLink = srcCell.querySelector("a");
      var src = [analyst, srcLink ? cleanText(srcLink.textContent) : cleanText(srcCell.textContent)].filter(Boolean).join(" — ");
      appendInContainer(srcCell, createFactCheckBtn({
        date: date,
        src: src,
        claim: [regionFocus, hypothesis].filter(Boolean).join(": "),
        description: impact
      }));
    });
  }

  // 2B. GeoPol & History Archive hypothesis cards (.hyp-card)
  document.querySelectorAll(".hyp-card").forEach(function (card) {
    var date = cleanText(card.querySelector(".hyp-date") && card.querySelector(".hyp-date").textContent);
    var analyst = cleanText(card.querySelector(".analyst-name") && card.querySelector(".analyst-name").textContent);
    var body = cleanText(card.querySelector(".hyp-body") && card.querySelector(".hyp-body").textContent);
    var badges = Array.from(card.querySelectorAll(".hyp-meta .badge")).map(function (b) {
      var t = cleanText(b.textContent);
      return (t === "NEW" || t === "UPDATED" || t === "ARCHIVED") ? "" : t;
    }).filter(Boolean);
    var srcLink = card.querySelector(".hyp-footer a.source-link, .hyp-footer a");
    var src = [analyst, srcLink ? cleanText(srcLink.textContent) : ""].filter(Boolean).join(" — ");
    var evEl = card.querySelector(".details-content .detail-item p");
    var desc = evEl ? cleanText(evEl.textContent) : "";
    var footer = card.querySelector(".hyp-footer");
    if (footer && !footer.querySelector(".osmint-fc-btn")) {
      var rightBox = footer.children && footer.children.length > 1 ? footer.children[1] : null;
      var btn = createFactCheckBtn({
        date: date,
        src: src,
        claim: (badges.length ? "[" + badges.join(" | ") + "] " : "") + body,
        description: desc
      });
      if (rightBox) {
        rightBox.appendChild(btn);
      } else {
        footer.appendChild(btn);
      }
    }
  });

  // 3A. Country Watch Upcoming / Recent Events table (#upcoming-section)
  var upSection = document.getElementById("upcoming-section");
  if (upSection) {
    upSection.querySelectorAll("tbody tr").forEach(function (tr) {
      var cells = tr.cells;
      if (!cells || cells.length < 8) return;
      var countryReg = cleanText(cells[0].textContent);
      var topic = cleanText(cells[1].textContent);
      var date = cleanText(cells[2].textContent);
      var cat = cleanText(cells[4].textContent);
      var dev = cleanText(cells[5].textContent);
      var impact = cleanText(cells[6].textContent);
      var srcCell = cells[7];
      var srcText = cleanText(srcCell.textContent);
      appendInContainer(srcCell, createFactCheckBtn({
        date: date,
        src: [countryReg, srcText].filter(Boolean).join(" — "),
        claim: [cat, topic, dev].filter(Boolean).join(": "),
        description: impact
      }));
    });
  }

  // 3B. Country Watch per-country card tables (.country-card)
  document.querySelectorAll(".country-card").forEach(function (card) {
    var countryTitle = cleanText(card.querySelector(".country-title") && card.querySelector(".country-title").textContent);
    card.querySelectorAll("tbody tr").forEach(function (tr) {
      var cells = tr.cells;
      if (!cells || cells.length < 6) return;
      var date = cleanText(cells[1].textContent);
      var cat = cleanText(cells[2].textContent);
      var dev = cleanText(cells[3].textContent);
      var impact = cleanText(cells[4].textContent);
      var srcCell = cells[5];
      var srcText = cleanText(srcCell.textContent);
      appendInContainer(srcCell, createFactCheckBtn({
        date: date,
        src: [countryTitle, srcText].filter(Boolean).join(" — "),
        claim: [cat, dev].filter(Boolean).join(": "),
        description: impact
      }));
    });
  });

  // 4. Sandbox Eval Preview (.eval-card)
  document.querySelectorAll(".eval-card").forEach(function (card) {
    var titleEl = card.querySelector(".card-header h2");
    var metaEl = card.querySelector(".card-header .meta");
    var metaTxt = metaEl ? cleanText(metaEl.textContent) : "";
    var pubMatch = metaTxt.match(/Published:\s*([^|]+)/i);
    var date = pubMatch ? cleanText(pubMatch[1]) : "";
    if (date.toLowerCase() === "n/a") date = "";
    var src = cleanText(titleEl && titleEl.textContent);
    var chMatch = metaTxt.match(/Channel:\s*([^|]+)/i);
    if (chMatch) src = cleanText(chMatch[1]) + (src ? " — " + src : "");

    card.querySelectorAll(".watcher-box li:not(.rej):not(.muted)").forEach(function (li) {
      if (li.querySelector(".osmint-fc-btn")) return;
      var txt = cleanText(li.textContent);
      if (!txt) return;
      var parts = txt.split(" — ");
      var claim = parts[0] || txt;
      var desc = parts.length > 1 ? parts.slice(1).join(" — ") : "";
      li.appendChild(createFactCheckBtn({
        date: date,
        src: src,
        claim: claim,
        description: desc
      }, "osmint-fc-inline"));
    });
  });
})();
</script>
"""


def inject_fact_check_widget(html_text: str) -> str:
    """Injects the Fact-Check button enhancer into a rendered HTML report once."""
    if not html_text or _WIDGET_MARKER in html_text:
        return html_text

    body_close = re.search(r"</body>", html_text, flags=re.IGNORECASE)
    if body_close:
        idx = body_close.start()
        return html_text[:idx] + _FACT_CHECK_SNIPPET + html_text[idx:]
    return html_text + _FACT_CHECK_SNIPPET
