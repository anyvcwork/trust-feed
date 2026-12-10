"use strict";

(function () {
  const DISCLAIMER = "Detected automatically. Verify at the source. Not legal advice.";

  const CATEGORY_LABELS = {
    cloud: "Cloud",
    data: "Data",
    ai: "AI",
    crm: "CRM",
    support: "Support",
    payments: "Payments",
    analytics: "Analytics",
    dev_tools: "Dev Tools",
    identity: "Identity",
    comms: "Comms",
    collaboration: "Collaboration",
  };

  const CHANGE_TYPE_META = {
    subprocessor_added: { label: "Subprocessor added", cls: "badge-added" },
    subprocessor_removed: { label: "Subprocessor removed", cls: "badge-removed" },
    subprocessor_updated: { label: "Subprocessor updated", cls: "badge-updated" },
    data_residency: { label: "Data residency", cls: "badge-info" },
    certification: { label: "Certification", cls: "badge-info" },
    dpa_terms: { label: "DPA terms", cls: "badge-dpa" },
    other: { label: "Trust page change", cls: "" },
  };

  const state = {
    vendors: [],
    changes: [],
    publicDelayDays: 7,
    generatedAt: null,
    activeCategory: "",
    activeVendorSlug: "",
    activeChangeType: "",
    changeQuery: "",
    vendorQuery: "",
    dialogVendorSlug: "",
  };

  function safeHttpsUrl(rawUrl) {
    if (typeof rawUrl !== "string" || !rawUrl.trim()) return null;
    try {
      const parsed = new URL(rawUrl.trim());
      if (parsed.protocol === "https:") {
        return parsed.toString();
      }
      return null;
    } catch (_err) {
      return null;
    }
  }

  function formatUtcDate(isoString) {
    if (!isoString) return "None yet";
    const d = new Date(isoString);
    if (Number.isNaN(d.getTime())) return String(isoString);
    return d.toISOString().slice(0, 10);
  }

  function formatUtcDateTime(isoString) {
    if (!isoString) return "-";
    const d = new Date(isoString);
    if (Number.isNaN(d.getTime())) return String(isoString);
    return d.toISOString().replace("T", " ").slice(0, 16) + " UTC";
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clearNode(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function showError(message) {
    const banner = document.getElementById("load-error");
    banner.textContent = message;
    banner.hidden = false;
  }

  function renderStats() {
    document.getElementById("stat-vendors").textContent = String(state.vendors.length);
    document.getElementById("stat-changes").textContent = String(state.changes.length);
    document.getElementById("stat-delay").textContent = state.publicDelayDays + " days";
    document.getElementById("delay-days-inline").textContent = String(state.publicDelayDays);
    document.getElementById("stat-updated").textContent = formatUtcDateTime(state.generatedAt);
  }

  function populateVendorSelect() {
    const select = document.getElementById("change-vendor-filter");
    clearNode(select);
    select.appendChild(el("option", "", "All vendors"));
    select.firstChild.value = "";

    const sorted = [...state.vendors].sort((a, b) =>
      String(a.name || "").localeCompare(String(b.name || ""))
    );
    for (const v of sorted) {
      const opt = el("option", "", v.name || v.slug);
      opt.value = v.slug || "";
      select.appendChild(opt);
    }
    select.value = state.activeVendorSlug;
  }

  function renderCategoryChips() {
    const container = document.getElementById("category-chips");
    clearNode(container);

    const categories = Array.from(
      new Set(state.vendors.map((v) => v.category).filter(Boolean))
    ).sort();

    const items = [{ value: "", label: "All (" + state.vendors.length + ")" }];
    for (const cat of categories) {
      const count = state.vendors.filter((v) => v.category === cat).length;
      items.push({
        value: cat,
        label: (CATEGORY_LABELS[cat] || cat) + " (" + count + ")",
      });
    }

    for (const item of items) {
      const btn = el("button", "chip", item.label);
      btn.type = "button";
      btn.setAttribute("aria-pressed", state.activeCategory === item.value ? "true" : "false");
      btn.addEventListener("click", () => {
        state.activeCategory = item.value;
        renderCategoryChips();
        renderVendors();
      });
      container.appendChild(btn);
    }
  }

  function updateClearButton() {
    const btn = document.getElementById("clear-filters-btn");
    const hasFilter = Boolean(
      state.activeVendorSlug || state.activeChangeType || state.changeQuery
    );
    btn.hidden = !hasFilter;
  }

  function renderChanges() {
    const container = document.getElementById("changes-list");
    clearNode(container);
    updateClearButton();

    const query = state.changeQuery.toLowerCase();
    const filtered = state.changes.filter((c) => {
      if (state.activeVendorSlug && c.vendor_slug !== state.activeVendorSlug) {
        return false;
      }
      if (state.activeChangeType && c.change_type !== state.activeChangeType) {
        return false;
      }
      if (query) {
        const haystack = [
          c.vendor_name,
          c.vendor_slug,
          c.summary,
          c.evidence,
          ...(Array.isArray(c.entities) ? c.entities : []),
        ]
          .filter(Boolean)
          .join(" ")
          .toLowerCase();
        if (!haystack.includes(query)) return false;
      }
      return true;
    });

    if (filtered.length === 0) {
      const empty = el("div", "empty-state");
      if (state.changes.length === 0) {
        empty.appendChild(el("h3", "", "No published changes yet"));
        empty.appendChild(
          el(
            "p",
            "",
            "Baselines are being monitored daily. Verified changes appear in this public feed after the " +
              state.publicDelayDays +
              "-day delay window."
          )
        );
      } else {
        empty.appendChild(el("h3", "", "No changes match your current filters"));
        empty.appendChild(
          el("p", "", "Try clearing the search box or switching the vendor or change-type filter.")
        );
      }
      container.appendChild(empty);
      return;
    }

    for (const c of filtered) {
      const card = el("article", "change-card");

      const top = el("div", "change-top");
      const titleGroup = el("div", "change-title-group");
      titleGroup.appendChild(el("span", "change-vendor", c.vendor_name || c.vendor_slug || "Vendor"));

      const meta = CHANGE_TYPE_META[c.change_type] || CHANGE_TYPE_META.other;
      titleGroup.appendChild(el("span", "badge " + meta.cls, meta.label));
      top.appendChild(titleGroup);

      const dateParts = ["Detected " + formatUtcDate(c.detected_at)];
      if (c.effective_date) {
        dateParts.push("Effective " + c.effective_date);
      }
      top.appendChild(el("span", "change-dates", dateParts.join(" | ")));
      card.appendChild(top);

      if (c.summary) {
        card.appendChild(el("p", "change-summary", c.summary));
      }

      if (c.evidence) {
        card.appendChild(el("blockquote", "change-evidence", c.evidence));
      }

      if (Array.isArray(c.entities) && c.entities.length > 0) {
        const entityRow = el("div", "entity-row");
        for (const entity of c.entities) {
          entityRow.appendChild(el("span", "entity-tag", entity));
        }
        card.appendChild(entityRow);
      }

      const footer = el("div", "change-footer");
      const safeSource = safeHttpsUrl(c.source_url);
      if (safeSource) {
        const link = el("a", "source-link", "Verify at source");
        link.href = safeSource;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        footer.appendChild(link);
      } else {
        footer.appendChild(el("span", "change-disclaimer", "Source URL unavailable"));
      }
      footer.appendChild(el("span", "change-disclaimer", DISCLAIMER));
      card.appendChild(footer);

      container.appendChild(card);
    }
  }

  function renderVendors() {
    const grid = document.getElementById("vendors-grid");
    clearNode(grid);

    const query = state.vendorQuery.toLowerCase();
    const filtered = state.vendors.filter((v) => {
      if (state.activeCategory && v.category !== state.activeCategory) {
        return false;
      }
      if (query) {
        const haystack = [
          v.name,
          v.slug,
          v.category,
          ...(Array.isArray(v.certifications) ? v.certifications : []),
          ...(Array.isArray(v.data_regions) ? v.data_regions : []),
        ]
          .filter(Boolean)
          .join(" ")
          .toLowerCase();
        if (!haystack.includes(query)) return false;
      }
      return true;
    });

    if (filtered.length === 0) {
      const empty = el("div", "empty-state");
      empty.appendChild(el("h3", "", "No matching vendors"));
      empty.appendChild(el("p", "", "Adjust your search or category filter."));
      grid.appendChild(empty);
      return;
    }

    for (const v of filtered) {
      const card = el("button", "vendor-card");
      card.type = "button";

      const top = el("div", "vendor-card-top");
      top.appendChild(el("h3", "vendor-name", v.name || v.slug));
      top.appendChild(el("span", "badge", CATEGORY_LABELS[v.category] || v.category || "other"));
      card.appendChild(top);

      const meta = el("div", "vendor-meta");
      const changeCount = state.changes.filter((c) => c.vendor_slug === v.slug).length;
      meta.appendChild(
        el(
          "span",
          "",
          v.last_change_at
            ? "Last verified change: " + formatUtcDate(v.last_change_at)
            : "No recent verified changes"
        )
      );
      meta.appendChild(
        el(
          "span",
          "",
          changeCount === 1
            ? "1 published change"
            : changeCount + " published changes"
        )
      );
      card.appendChild(meta);

      const tags = el("div", "vendor-tags");
      const certs = Array.isArray(v.certifications) ? v.certifications : [];
      const regions = Array.isArray(v.data_regions) ? v.data_regions : [];
      const subs = Array.isArray(v.subprocessors) ? v.subprocessors : [];

      for (const cert of certs.slice(0, 3)) {
        tags.appendChild(el("span", "entity-tag", cert));
      }
      if (regions.length > 0) {
        tags.appendChild(el("span", "entity-tag", "Regions: " + regions.join(", ")));
      }
      if (subs.length > 0) {
        tags.appendChild(el("span", "entity-tag", subs.length + " subprocessors"));
      }
      if (tags.childNodes.length > 0) {
        card.appendChild(tags);
      }

      card.addEventListener("click", () => openVendorDialog(v));
      grid.appendChild(card);
    }
  }

  function openVendorDialog(vendor) {
    const dialog = document.getElementById("vendor-dialog");
    const body = document.getElementById("dialog-body");
    clearNode(body);

    state.dialogVendorSlug = vendor.slug || "";
    document.getElementById("dialog-vendor-name").textContent = vendor.name || vendor.slug;
    document.getElementById("dialog-vendor-meta").textContent =
      (CATEGORY_LABELS[vendor.category] || vendor.category || "Vendor") +
      " | Slug: " +
      (vendor.slug || "");

    const safeWeb = safeHttpsUrl(vendor.website);
    if (safeWeb) {
      const p = el("p", "");
      p.appendChild(document.createTextNode("Website: "));
      const a = el("a", "source-link", safeWeb);
      a.href = safeWeb;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      p.appendChild(a);
      body.appendChild(p);
    }

    const certs = Array.isArray(vendor.certifications) ? vendor.certifications : [];
    const regions = Array.isArray(vendor.data_regions) ? vendor.data_regions : [];
    if (certs.length > 0) {
      body.appendChild(el("p", "", "Certifications: " + certs.join(", ")));
    }
    if (regions.length > 0) {
      body.appendChild(el("p", "", "Data regions: " + regions.join(", ")));
    }

    const subs = Array.isArray(vendor.subprocessors) ? vendor.subprocessors : [];
    if (subs.length > 0) {
      const table = el("table", "subprocessor-table");
      const thead = document.createElement("thead");
      const headerRow = document.createElement("tr");
      headerRow.appendChild(el("th", "", "Subprocessor"));
      headerRow.appendChild(el("th", "", "Purpose"));
      headerRow.appendChild(el("th", "", "Location"));
      thead.appendChild(headerRow);
      table.appendChild(thead);

      const tbody = document.createElement("tbody");
      for (const sp of subs) {
        const tr = document.createElement("tr");
        tr.appendChild(el("td", "", sp.name || ""));
        tr.appendChild(el("td", "", sp.purpose || ""));
        tr.appendChild(el("td", "", sp.location || ""));
        tbody.appendChild(tr);
      }
      table.appendChild(tbody);
      body.appendChild(table);
    } else {
      body.appendChild(
        el(
          "p",
          "section-sub",
          "Structured subprocessor table has not been populated for this vendor yet. Check verified change alerts and always confirm at the vendor source page."
        )
      );
    }

    if (typeof dialog.showModal === "function") {
      dialog.showModal();
    }
  }

  function syncUrlParam() {
    const url = new URL(window.location.href);
    if (state.activeVendorSlug) {
      url.searchParams.set("vendor", state.activeVendorSlug);
    } else {
      url.searchParams.delete("vendor");
    }
    window.history.replaceState({}, "", url.toString());
  }

  function wireControls() {
    const changeSearch = document.getElementById("change-search");
    const vendorSelect = document.getElementById("change-vendor-filter");
    const typeSelect = document.getElementById("change-type-filter");
    const vendorSearch = document.getElementById("vendor-search");
    const clearBtn = document.getElementById("clear-filters-btn");
    const dialog = document.getElementById("vendor-dialog");
    const dialogClose = document.getElementById("dialog-close-btn");
    const dialogFilter = document.getElementById("dialog-filter-btn");

    changeSearch.addEventListener("input", () => {
      state.changeQuery = changeSearch.value.trim();
      renderChanges();
    });

    vendorSelect.addEventListener("change", () => {
      state.activeVendorSlug = vendorSelect.value;
      syncUrlParam();
      renderChanges();
    });

    typeSelect.addEventListener("change", () => {
      state.activeChangeType = typeSelect.value;
      renderChanges();
    });

    vendorSearch.addEventListener("input", () => {
      state.vendorQuery = vendorSearch.value.trim();
      renderVendors();
    });

    clearBtn.addEventListener("click", () => {
      state.activeVendorSlug = "";
      state.activeChangeType = "";
      state.changeQuery = "";
      changeSearch.value = "";
      vendorSelect.value = "";
      typeSelect.value = "";
      syncUrlParam();
      renderChanges();
    });

    dialogClose.addEventListener("click", () => dialog.close());
    dialog.addEventListener("click", (event) => {
      if (event.target === dialog) dialog.close();
    });
    dialogFilter.addEventListener("click", () => {
      state.activeVendorSlug = state.dialogVendorSlug;
      vendorSelect.value = state.activeVendorSlug;
      syncUrlParam();
      renderChanges();
      dialog.close();
      document.getElementById("changes-section").scrollIntoView({ behavior: "smooth" });
    });
  }

  async function init() {
    wireControls();

    const params = new URLSearchParams(window.location.search);
    const initialVendor = params.get("vendor");
    if (initialVendor) {
      state.activeVendorSlug = initialVendor;
    }

    try {
      const [vendorsResp, changesResp] = await Promise.all([
        fetch("./data/vendors.json", { cache: "no-cache" }),
        fetch("./data/changes.json", { cache: "no-cache" }),
      ]);

      if (!vendorsResp.ok || !changesResp.ok) {
        throw new Error(
          "Could not load static data files (HTTP " +
            vendorsResp.status +
            " / " +
            changesResp.status +
            ")."
        );
      }

      const vendorsData = await vendorsResp.json();
      const changesData = await changesResp.json();

      state.vendors = Array.isArray(vendorsData.vendors) ? vendorsData.vendors : [];
      state.changes = Array.isArray(changesData.changes) ? changesData.changes : [];
      state.publicDelayDays =
        typeof changesData.public_delay_days === "number" ? changesData.public_delay_days : 7;
      state.generatedAt = changesData.generated_at || vendorsData.generated_at || null;

      renderStats();
      populateVendorSelect();
      renderCategoryChips();
      renderChanges();
      renderVendors();
    } catch (err) {
      showError("Failed to load feed data: " + (err && err.message ? err.message : String(err)));
      clearNode(document.getElementById("changes-list"));
      clearNode(document.getElementById("vendors-grid"));
    }
  }

  document.addEventListener("DOMContentLoaded", init);
})();
