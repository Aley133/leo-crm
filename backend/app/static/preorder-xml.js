"use strict";
(() => {
  const panel = document.querySelector("#preorder-xml");
  if (!panel) return;

  const control = name => panel.querySelector(`#preorder-xml-${name}`);
  const fileInput = control("file");
  const backupInput = control("backup");
  const mode = control("mode");
  const search = control("search");
  const rows = control("rows");
  const status = control("status");
  const downloadButton = control("download");
  const backupButton = control("save-backup");
  const moreButton = control("more");
  let catalog;
  let candidates = [];
  let skipped = 0;
  let backup;
  let readVersion = 0;
  let limit = 100;
  const selected = new Set();

  const children = (element, name) => Array.from(element?.children || []).filter(child => child.localName === name);
  const child = (element, name) => children(element, name)[0];
  const preorder = node => node.getAttribute("preOrder") ?? node.getAttribute("preorder");
  const positiveDays = value => /^\d+$/.test(value ?? "") && Number(value) > 0;
  const storeKey = (sku, storeId) => JSON.stringify([sku, storeId]);

  function parseCatalog(source) {
    if (/<!DOCTYPE/i.test(source)) throw Error("Загрузи прайс-лист Kaspi в XML без DOCTYPE.");
    const doc = new DOMParser().parseFromString(source, "application/xml");
    const root = doc.documentElement;
    const offers = child(root, "offers");
    const merchantId = child(root, "merchantid")?.textContent.trim();
    if (root?.localName !== "kaspi_catalog" || doc.getElementsByTagName("parsererror").length || !offers || !merchantId) {
      throw Error("Не удалось прочитать Kaspi XML. Проверь, что это прайс-лист с merchantid и списком offers.");
    }
    const entries = new Map();
    const skus = new Set();
    for (const offer of children(offers, "offer")) {
      const sku = offer.getAttribute("sku")?.trim();
      if (!sku || skus.has(sku)) throw Error("В XML есть товар без SKU или с повторяющимся SKU.");
      skus.add(sku);
      const name = child(offer, "model")?.textContent.trim() || sku;
      for (const node of children(child(offer, "availabilities"), "availability")) {
        const storeId = node.getAttribute("storeId")?.trim();
        const key = storeKey(sku, storeId);
        if (!storeId || entries.has(key)) throw Error(`Проверь коды складов у SKU ${sku}. Найден пустой или повторяющийся storeId.`);
        entries.set(key, {sku, storeId, name, node});
      }
    }
    return {doc, merchantId, entries, company:child(root, "company")?.textContent.trim()};
  }

  function pauseCandidates(entries) {
    return Array.from(entries.values()).filter(({node}) =>
      positiveDays(preorder(node)) && (node.getAttribute("available") ?? "yes").toLowerCase() === "yes");
  }

  function restoreCandidates(source, input) {
    const saved = JSON.parse(input);
    if (saved?.version !== 1 || !Array.isArray(saved.entries)) throw Error("Выбери файл данных для возврата, сохранённый при снятии.");
    if (saved.merchantId !== source.merchantId) throw Error("XML и данные для возврата относятся к разным магазинам.");
    const found = [];
    const seen = new Set();
    let omitted = 0;
    for (const row of saved.entries) {
      if (!row || typeof row.sku !== "string" || typeof row.storeId !== "string" ||
          typeof row.preOrder !== "string" || !positiveDays(row.preOrder) ||
          (row.stockCount !== null && (typeof row.stockCount !== "string" || !/^\d+$/.test(row.stockCount))) ||
          (row.available !== null && (typeof row.available !== "string" || row.available.toLowerCase() !== "yes"))) {
        throw Error("В файле возврата есть некорректные данные.");
      }
      const key = storeKey(row.sku, row.storeId);
      if (seen.has(key)) throw Error("В файле возврата есть повторяющиеся позиции.");
      seen.add(key);
      const match = source.entries.get(key);
      const node = match?.node;
      const stock = node?.getAttribute("stockCount");
      const days = node ? preorder(node) : null;
      if (!node || node.getAttribute("available")?.toLowerCase() !== "no" ||
          (stock !== null && !/^0+$/.test(stock)) || (days !== null && !/^0+$/.test(days))) {
        omitted += 1;
        continue;
      }
      found.push({...match, original:row});
    }
    return {found, omitted};
  }

  function groupRows(entries) {
    const grouped = new Map();
    for (const entry of entries) {
      if (!grouped.has(entry.sku)) grouped.set(entry.sku, {sku:entry.sku, name:entry.name, stores:[]});
      grouped.get(entry.sku).stores.push(entry);
    }
    return Array.from(grouped.values());
  }

  function render() {
    const query = search.value.trim().toLocaleLowerCase("ru-RU");
    const visible = candidates.filter(row => `${row.name} ${row.sku}`.toLocaleLowerCase("ru-RU").includes(query));
    const fragment = document.createDocumentFragment();
    for (const row of visible.slice(0, limit)) {
      const tr = document.createElement("tr");
      const check = document.createElement("input");
      check.type = "checkbox";
      check.value = row.sku;
      check.checked = selected.has(row.sku);
      check.setAttribute("aria-label", `Выбрать ${row.name}, SKU ${row.sku}`);
      tr.insertCell().append(check);
      const item = tr.insertCell();
      const name = document.createElement("strong");
      name.textContent = row.name;
      item.append(name, document.createElement("br"), `SKU ${row.sku}`);
      tr.insertCell().textContent = row.stores.map(store =>
        `${store.storeId} · ${store.original?.preOrder ?? preorder(store.node)} дн.`).join(", ");
      fragment.append(tr);
    }
    rows.replaceChildren(fragment);
    control("selection").hidden = !candidates.length;
    moreButton.hidden = visible.length <= limit;
    updateSelection();
  }

  function updateSelection() {
    const shop = catalog.company ? `${catalog.company} · ${catalog.merchantId}` : `магазин ${catalog.merchantId}`;
    status.textContent = candidates.length ? `${shop} · выбрано ${selected.size} из ${candidates.length} товаров.`
      : `${shop} · подходящих предзаказов нет.`;
    if (skipped) status.textContent += ` Пропущено складских строк ${skipped} · отсутствуют в XML или их наличие уже изменилось.`;
    downloadButton.disabled = !selected.size;
    control("all").disabled = selected.size === candidates.length;
    control("clear").disabled = !selected.size;
  }

  async function readFiles() {
    const version = ++readVersion;
    const restoring = mode.value === "restore";
    const file = fileInput.files[0];
    const restoreFile = backupInput.files[0];
    catalog = null;
    backup = null;
    candidates = [];
    selected.clear();
    skipped = 0;
    limit = 100;
    search.value = "";
    backupButton.hidden = true;
    control("selection").hidden = true;
    control("backup-panel").hidden = !restoring;
    if (!file || (restoring && !restoreFile)) {
      status.textContent = restoring ? "Загрузи XML и данные для возврата." : "Загрузи XML, выгруженный из кабинета Kaspi.";
      return;
    }
    status.textContent = "Читаю файлы…";
    try {
      const [xml, json] = await Promise.all([file.text(), restoring ? restoreFile.text() : null]);
      if (version !== readVersion) return;
      catalog = parseCatalog(xml);
      const result = restoring ? restoreCandidates(catalog, json) : {found:pauseCandidates(catalog.entries), omitted:0};
      candidates = groupRows(result.found);
      skipped = result.omitted;
      render();
    } catch (error) {
      if (readVersion === version) status.textContent = error instanceof SyntaxError ? "Не удалось прочитать файл данных для возврата." : error.message;
    }
  }

  function save(content, filename, type) {
    const link = document.createElement("a");
    link.href = URL.createObjectURL(new Blob([content], {type}));
    const url = link.href;
    link.download = filename;
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 2000);
  }

  function setAttribute(node, name, value) {
    if (value === null) node.removeAttribute(name);
    else node.setAttribute(name, value);
  }

  downloadButton.addEventListener("click", () => {
    if (!catalog || !selected.size) return;
    const restoring = mode.value === "restore";
    const changes = candidates.filter(row => selected.has(row.sku)).flatMap(row => row.stores);
    const entries = new Map(changes.map(entry => [storeKey(entry.sku, entry.storeId), entry]));
    const serializer = new XMLSerializer();
    const copy = parseCatalog(serializer.serializeToString(catalog.doc));
    const original = [];
    for (const [key, entry] of entries) {
      const node = copy.entries.get(key).node;
      const saved = entry.original;
      if (!restoring) original.push({sku:entry.sku, storeId:entry.storeId,
        preOrder:preorder(node), available:node.getAttribute("available"), stockCount:node.getAttribute("stockCount")});
      node.removeAttribute("preorder");
      setAttribute(node, "preOrder", restoring ? saved.preOrder : null);
      setAttribute(node, "stockCount", restoring ? saved.stockCount : "0");
      setAttribute(node, "available", restoring ? saved.available : "no");
    }
    const body = serializer.serializeToString(copy.doc).replace(/^\s*<\?xml\s[^?]*\?>\s*/, "");
    const xml = '<?xml version="1.0" encoding="UTF-8"?>\n' + body;
    const validated = new DOMParser().parseFromString(xml, "application/xml");
    if (validated.documentElement?.localName !== "kaspi_catalog" || validated.getElementsByTagName("parsererror").length) {
      status.textContent = "Экспорт остановлен. Не удалось сформировать корректный XML.";
      return;
    }
    const operation = restoring ? "restored" : "paused";
    const base = fileInput.files[0].name.replace(/\.xml$/i, "");
    save(xml, `${base}_preorders_${operation}.xml`, "application/xml;charset=utf-8");
    if (!restoring) {
      backup = {base, data:{version:1, merchantId:catalog.merchantId, entries:original}};
      backupButton.hidden = false;
    }
    status.textContent = `XML скачивается · изменено товаров ${selected.size}, складских строк ${changes.length}.`;
    if (!restoring) status.textContent += " Сохрани данные для возврата этой партии.";
  });

  backupButton.addEventListener("click", () => {
    if (backup) save(JSON.stringify(backup.data, null, 2), `${backup.base}_preorders_restore.json`, "application/json;charset=utf-8");
  });
  control("all").addEventListener("click", () => { candidates.forEach(row => selected.add(row.sku)); render(); });
  control("clear").addEventListener("click", () => { selected.clear(); render(); });
  moreButton.addEventListener("click", () => { limit += 100; render(); });
  search.addEventListener("input", () => { limit = 100; render(); });
  rows.addEventListener("change", event => {
    const check = event.target;
    if (check.type !== "checkbox") return;
    if (check.checked) selected.add(check.value);
    else selected.delete(check.value);
    updateSelection();
  });
  for (const input of [fileInput, backupInput, mode]) input.addEventListener("change", readFiles);
})();
