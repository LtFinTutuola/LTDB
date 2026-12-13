/**
 * staging.js
 * Manages the staging split-screen panel:
 *  - Renders blueprint cards with click-to-edit fields
 *  - Maintains an operations queue with deduplication
 *  - Submits revision batches to PUT /ingestion/staging/{job_id}
 *  - Handles photo proposal display and retry
 */
import * as api from './api.js';
import {
    appState, Mode, setMode,
    addMessage, getDetailPanel, exitSplitScreen, _esc,
} from './main.js';
import { setupBarcodeScanner } from './barcode_scanner.js';
import { requestPhotoUpload } from './photo_upload_helper.js';
import { openImageModal } from './image_modal.js';

// ---- Module state ----
let _activePhotoIndices = {};
let _jobId = null;
let _stagingData = null;
let _operationsQueue = [];
let _categoryHierarchy = null;
let _categoryHierarchyBrandId = null;
const _categoryHierarchyByBrand = {};
let _currentMobileBp = null;
let _currentMobileItem = null;
let _activeMobStagingScanInput = null;

function _getBrandHasEan() {
    if (typeof _stagingData?.brand_has_ean === 'boolean') {
        return _stagingData.brand_has_ean;
    }
    const brandId = _stagingData?.brand_id;
    const brandName = (_stagingData?.brand_name || '').trim().toLowerCase();
    const brands = window.__LTDB_BRANDS__ || [];
    const match = brands.find(b =>
        (brandId && String(b.id) === String(brandId)) ||
        (brandName && (b.name || '').trim().toLowerCase() === brandName)
    );
    return match ? match.has_ean !== false : true;
}

function _isSingleItemJob() {
    return _stagingData?.job_type === 'SINGLE_ITEM_IMPORT';
}

function _getItemBarcodesArray(item) {
    const qty = Math.max(1, parseInt(item?.quantity ?? 1, 10) || 1);
    if (Array.isArray(item?.barcodes)) {
        const arr = item.barcodes.slice(0, qty).map(b => (b ? String(b).trim() : ''));
        while (arr.length < qty) arr.push('');
        return arr;
    }
    if (qty === 1) {
        return [item?.barcode ? String(item.barcode).trim() : ''];
    }
    const first = item?.barcode ? String(item.barcode).trim() : '';
    return [first, ...Array(qty - 1).fill('')];
}

function _syncFooterActionBtn() {
    const panel = getDetailPanel();
    if (!panel) return;
    const footer = panel.querySelector('.detail-panel__footer');
    if (!footer) return;
    const btn = footer.querySelector('button.primary-btn');
    if (!btn) return;

    const pendingReconciliations = (_stagingData?.heuristic_reconciliations || []).filter(
        r => r && r.requires_confirmation && r.status === 'PENDING_USER_CONFIRMATION'
    );
    const pendingHitlCount = pendingReconciliations.length;
    const hasChanges = _operationsQueue.length > 0;

    if (hasChanges && !btn.classList.contains('btn-apply-changes')) {
        btn.className = 'btn-apply-changes primary-btn';
        btn.disabled = false;
        btn.removeAttribute('title');
        btn.style.cursor = 'pointer';
        btn.style.opacity = '1';
        btn.style.background = 'var(--warning)';
        btn.textContent = 'Applica modifiche';
        btn.replaceWith(btn.cloneNode(true));
        footer.querySelector('.btn-apply-changes')?.addEventListener('click', submitRevisions);
    } else if (!hasChanges && !btn.classList.contains('btn-confirm-import')) {
        btn.className = 'btn-confirm-import primary-btn';
        btn.disabled = pendingHitlCount > 0;
        btn.style.cursor = pendingHitlCount > 0 ? 'not-allowed' : 'pointer';
        btn.style.opacity = pendingHitlCount > 0 ? '0.6' : '1';
        btn.style.background = 'var(--success)';
        btn.textContent = pendingHitlCount > 0 ? '⚠️ Decisione in attesa' : '✅ Conferma e importa';
        btn.replaceWith(btn.cloneNode(true));
        footer.querySelector('.btn-confirm-import')?.addEventListener('click', _handleConfirm);
    }
}

// Fields treated as comma-separated arrays in the UI
const LIST_FIELDS = new Set(['colors', 'tags', 'materials']);

async function _ensureCategoryHierarchy(data) {
    let brandId = data?.brand_id || data?.data?.brand_id || null;
    let brandName = data?.brand_name || data?.data?.brand_name || null;
    if (!brandId && (data?.blueprints || data?.data?.blueprints)?.length > 0) {
        const bps = data?.blueprints || data?.data?.blueprints || [];
        brandId = bps[0]?.brand_id || null;
    }
    if (!brandId && brandName) {
        const local = (window.__LTDB_BRANDS__ || []).find(
            x => (x.name || '').trim().toLowerCase() === String(brandName).trim().toLowerCase()
        );
        if (local) brandId = local.id;
        if (!brandId) {
            try {
                const res = await api.getBrands();
                const brands = Array.isArray(res) ? res : (res?.data || res?.brands || []);
                const b = brands.find(x => (x.name || '').trim().toLowerCase() === String(brandName).trim().toLowerCase());
                if (b) brandId = b.id;
            } catch (e) {
                console.error("Failed to fetch brands", e);
            }
        }
    }
    if (!brandId) {
        _categoryHierarchy = {};
        _categoryHierarchyBrandId = null;
        return;
    }
    const cached = _categoryHierarchyByBrand[brandId];
    if (cached && Object.keys(cached).length > 0) {
        _categoryHierarchy = cached;
        _categoryHierarchyBrandId = brandId;
        return;
    }
    try {
        const res = await api.getBrandCategories(brandId);
        const fetched = (res && typeof res === 'object' && res.data && typeof res.data === 'object' && !res.sub_categories)
            ? res.data
            : (res || {});
        _categoryHierarchy = (fetched && typeof fetched === 'object') ? fetched : {};
        _categoryHierarchyBrandId = brandId;
        if (Object.keys(_categoryHierarchy).length > 0) {
            _categoryHierarchyByBrand[brandId] = _categoryHierarchy;
        }
    } catch (e) {
        console.error("Failed to fetch category hierarchy", e);
        _categoryHierarchy = {};
        _categoryHierarchyBrandId = null;
    }
}

function _extractCatLabel(val) {
    if (!val) return '';
    if (typeof val === 'string') return val.trim();
    if (typeof val === 'object') return String(val.description || val.name || '').trim();
    return '';
}

function _resolveBlueprintCategoryLabels(bp) {
    let catDesc = _extractCatLabel(bp?.category);
    let subCatDesc = _extractCatLabel(bp?.sub_category);
    const hasHierarchy = Boolean(_categoryHierarchy && Object.keys(_categoryHierarchy).length > 0);
    if (hasHierarchy) {
        const macroKeys = Object.keys(_categoryHierarchy);
        const matchedDirectMacro = macroKeys.find(m => m.trim().toLowerCase() === catDesc.toLowerCase());
        if (matchedDirectMacro) {
            catDesc = matchedDirectMacro;
            const subs = Object.keys(_categoryHierarchy[matchedDirectMacro]?.sub_categories || {});
            const matchedSub = subs.find(s => s.trim().toLowerCase() === subCatDesc.toLowerCase());
            if (matchedSub) {
                subCatDesc = matchedSub;
            }
        } else {
            // Check if catDesc was actually a subcategory name, or if subCatDesc matches any macro's subcategory
            const candidateSub = catDesc || subCatDesc;
            if (candidateSub) {
                for (const m of macroKeys) {
                    const subs = Object.keys(_categoryHierarchy[m]?.sub_categories || {});
                    const matchedSub = subs.find(s => s.trim().toLowerCase() === candidateSub.toLowerCase());
                    if (matchedSub) {
                        subCatDesc = matchedSub;
                        catDesc = m;
                        break;
                    }
                }
            }
        }
    }
    return { catDesc, subCatDesc, hasHierarchy };
}

function _buildMacroOptionsHtml(catDesc, hasHierarchy) {
    if (!hasHierarchy) {
        return catDesc ? `<option value="${_esc(catDesc)}" selected>${_esc(catDesc)}</option>` : '';
    }
    let matchedMacro = null;
    let html = Object.keys(_categoryHierarchy).map(c => {
        const isSel = Boolean(catDesc) && c.trim().toLowerCase() === catDesc.toLowerCase();
        if (isSel) matchedMacro = c;
        return `<option value="${_esc(c)}" ${isSel ? 'selected' : ''}>${_esc(c)}</option>`;
    }).join('');
    if (catDesc && !matchedMacro) {
        html += `<option value="${_esc(catDesc)}" selected>${_esc(catDesc)}</option>`;
    }
    return html;
}

function _buildSubCatOptionsHtml(selectedMacro, selectedSub, hasHierarchy) {
    const matchedMacro = Object.keys(_categoryHierarchy || {}).find(
        c => c.trim().toLowerCase() === (selectedMacro || '').trim().toLowerCase()
    ) || selectedMacro;
    if (!hasHierarchy || !matchedMacro || !_categoryHierarchy[matchedMacro]) {
        return selectedSub ? `<option value="${_esc(selectedSub)}" selected>${_esc(selectedSub)}</option>` : '';
    }
    const subs = Object.keys(_categoryHierarchy[matchedMacro].sub_categories || {});
    let matchedSub = false;
    let html = subs.map(sc => {
        const isSel = Boolean(selectedSub) && sc.trim().toLowerCase() === selectedSub.trim().toLowerCase();
        if (isSel) matchedSub = true;
        return `<option value="${_esc(sc)}" ${isSel ? 'selected' : ''}>${_esc(sc)}</option>`;
    }).join('');
    if (selectedSub && !matchedSub) {
        html += `<option value="${_esc(selectedSub)}" selected>${_esc(selectedSub)}</option>`;
    }
    return html;
}

// ---- Public API ----

export async function renderStagingPanel(data, jobId) {
    _jobId = jobId;
    _stagingData = JSON.parse(JSON.stringify(data)); // deep copy
    _operationsQueue = [];
    _initPhotoUrlModalListeners();

    if (_stagingData.brand_id && !_stagingData.brand_name) {
        const local = (window.__LTDB_BRANDS__ || []).find(x => x.id === _stagingData.brand_id);
        if (local) _stagingData.brand_name = local.name;
        if (!_stagingData.brand_name) {
            try {
                const res = await api.getBrands();
                const brands = Array.isArray(res) ? res : (res?.data || res?.brands || []);
                const b = brands.find(x => x.id === _stagingData.brand_id);
                if (b) _stagingData.brand_name = b.name;
            } catch (e) {
                console.error("Failed to fetch brands", e);
            }
        }
    }

    await _ensureCategoryHierarchy(_stagingData);

    _render();
}

export async function submitRevisions() {
    if (_operationsQueue.length === 0) {
        addMessage('Nessuna modifica da applicare.', 'system');
        return;
    }
    try {
        const result = await api.submitRevisions(_jobId, _operationsQueue);
        _operationsQueue = [];
        _stagingData = result.data;
        _render();
    } catch (err) {
        addMessage(`❌ Errore: ${err.message}`, 'error');
    }
}

// ---- Rendering ----

function _render() {
    const panel = getDetailPanel();
    if (!panel) return;

    const oldContent = document.getElementById('staging-content');
    const scrollPos = oldContent ? oldContent.scrollTop : 0;
    const wasMobilePanelOpen = panel.classList.contains('mobile-staging-panel-open');
    const activeItemId = _currentMobileItem?.item_id;
    const activeBpId = _currentMobileBp?.id;

    const grouped = _groupByBlueprint(_stagingData);
    const photoProposals = _stagingData?.photo_proposals || {};
    const itemsCount = (_stagingData?.items || []).length;

    // Filter pending reconciliations: hide incoming items and their blueprints while pending confirmation
    const pendingReconciliations = (_stagingData?.heuristic_reconciliations || []).filter(
        r => r && r.requires_confirmation && r.status === 'PENDING_USER_CONFIRMATION'
    );
    const pendingBpIds = new Set();
    const pendingItemIds = new Set();
    for (const rec of pendingReconciliations) {
        for (const bpId of (rec.staging_blueprint_ids || [])) {
            pendingBpIds.add(bpId);
        }
        for (const it of (rec.incoming_items || [])) {
            if (it.item_id) pendingItemIds.add(it.item_id);
        }
    }

    const visibleGrouped = new Map();
    for (const [bpId, { blueprint, items }] of grouped) {
        if (pendingBpIds.has(bpId)) {
            continue;
        }
        const visibleItems = items.filter(it => !pendingItemIds.has(it.item_id));
        if (visibleItems.length > 0) {
            visibleGrouped.set(bpId, { blueprint, items: visibleItems });
        }
    }

    const countLabel = (visibleGrouped.size === 0 && pendingReconciliations.length > 0)
        ? 'In attesa di conferma'
        : `${itemsCount} elementi`;

    let html = `
        <div class="detail-panel__header">
            <button class="btn-close-panel btn-close-panel--mobile" title="Torna">
                <span class="material-symbols-rounded">arrow_back</span>
            </button>
            <div class="detail-panel__header-title-box">
                <h2 class="detail-panel__title">Revisione dati</h2>
                <span class="detail-panel__count" style="font-size:12px;color:var(--text-muted)">${countLabel}</span>
            </div>
            <div class="detail-panel__header-actions">
                <button class="btn-refresh-panel" title="Ricarica">
                    <span class="material-symbols-rounded" style="font-size:20px;">refresh</span>
                </button>
                <button class="btn-close-panel btn-close-panel--desktop" title="Chiudi">✕</button>
            </div>
        </div>
        <div class="detail-panel__content" id="staging-content" style="flex:1;overflow-y:auto;">
    `;

    html += _buildHeuristicReconciliationsSection(pendingReconciliations, photoProposals);

    if (visibleGrouped.size === 0) {
        if (pendingReconciliations.length === 0) {
            html += `<div class="empty-state"><span class="empty-state__icon">📋</span><p class="empty-state__text">Nessun elemento da rivedere</p></div>`;
        }
    } else {
        // Desktop View: Blueprint Cards with Tables
        html += `<div class="staging-desktop-view">`;
        for (const [bpId, { blueprint, items }] of visibleGrouped) {
            html += _buildBlueprintCard(blueprint, items, photoProposals);
        }
        html += `</div>`;

        // Mobile View: Flat continuous list of items
        html += `<div class="staging-mobile-view">`;
        html += _buildMobileStagingList(visibleGrouped, photoProposals);
        html += `</div>`;
    }

    html += '</div>';

    const pendingHitlCount = pendingReconciliations.length;
    const hasChanges = _operationsQueue.length > 0;
    const btnText = hasChanges
        ? 'Applica modifiche'
        : (pendingHitlCount > 0 ? `⚠️ Decisione in attesa` : '✅ Conferma e importa');
    const btnClass = hasChanges ? 'btn-apply-changes' : 'btn-confirm-import';
    const confirmDisabledAttr = (!hasChanges && pendingHitlCount > 0) ? 'disabled title="Conferma o rifiuta prima la coincidenza rilevata"' : '';

    html += `
        <div class="detail-panel__footer" style="padding: var(--space-md) var(--space-lg); display: flex; justify-content: flex-end;">
            <button class="${btnClass} primary-btn" ${confirmDisabledAttr} style="padding: 10px 20px; border-radius: var(--radius-pill); border: none; font-weight: 600; cursor: ${(!hasChanges && pendingHitlCount > 0) ? 'not-allowed' : 'pointer'}; opacity: ${(!hasChanges && pendingHitlCount > 0) ? '0.6' : '1'}; background: ${hasChanges ? 'var(--warning)' : 'var(--success)'}; color: #fff;">${btnText}</button>
        </div>
    `;

    // Dedicated Mobile Panel for Editing/Deleting Staged Article
    html += _buildMobileStagingPanel();

    panel.innerHTML = html;

    const newContent = document.getElementById('staging-content');
    if (newContent) {
        newContent.scrollTop = scrollPos;
    }

    panel.querySelectorAll('.btn-close-panel').forEach(btn => {
        btn.addEventListener('click', exitSplitScreen);
    });

    panel.querySelectorAll('.btn-refresh-panel').forEach(btn => {
        btn.addEventListener('click', _handleRefresh);
    });

    const applyBtn = panel.querySelector('.btn-apply-changes');
    if (applyBtn) applyBtn.addEventListener('click', submitRevisions);

    const confirmBtn = panel.querySelector('.btn-confirm-import');
    if (confirmBtn) confirmBtn.addEventListener('click', _handleConfirm);

    panel.querySelectorAll('.btn-hitl-confirm').forEach(btn => {
        btn.addEventListener('click', () => _handleHeuristicDecision(btn.dataset.recId, 'confirm_heuristic_reconciliation'));
    });
    panel.querySelectorAll('.btn-hitl-reject').forEach(btn => {
        btn.addEventListener('click', () => _handleHeuristicDecision(btn.dataset.recId, 'reject_heuristic_reconciliation'));
    });

    _attachListeners();

    // Preserve mobile edit panel state if open during refresh or photo retry
    if (wasMobilePanelOpen && activeItemId && activeBpId) {
        const refreshedBp = _stagingData?.blueprints?.find(b => b.id === activeBpId);
        const refreshedIt = _stagingData?.items?.find(i => i.item_id === activeItemId);
        if (refreshedBp && refreshedIt) {
            openStagingMobilePanel(refreshedBp, refreshedIt);
        } else {
            panel.classList.remove('mobile-staging-panel-open');
        }
    } else {
        panel.classList.remove('mobile-staging-panel-open');
    }
}

function _buildMobileStagingList(grouped, photoProposals) {
    let listHtml = '<div class="staging-mobile-list">';
    const brandName = _stagingData?.brand_name || 'Brand';

    for (const [bpId, { blueprint, items }] of grouped) {
        const { catDesc, subCatDesc } = _resolveBlueprintCategoryLabels(blueprint);
        let catText = catDesc;
        if (subCatDesc) {
            catText = catText ? `${catText} ↳ ${subCatDesc}` : subCatDesc;
        }

        const isNewBadge = blueprint.is_new ? '<span class="badge-new" style="margin-left: 6px; font-size: 10px; padding: 1px 6px;">Nuovo</span>' : '';
        const isUnverifiedIcon = blueprint.web_search_unverified
            ? `<span class="unverified-web-wrap" tabindex="0"><span class="material-symbols-rounded unverified-web-icon" aria-label="Dati non confermati da ricerca web">warning</span><span class="unverified-web-tooltip" role="tooltip">Attenzione: i dati per questo articolo non sono confermati da una ricerca sul web e necessitano di una revisione manuale.</span></span>`
            : '';

        for (const item of items) {
            const proposal = _findProposal(photoProposals, item.item_id);
            const photoUrl = proposal?.url || proposal?.photo_url || null;

            const photoHtml = photoUrl
                ? `<img src="${_esc(photoUrl)}" alt="" onerror="this.style.display='none';if(this.nextElementSibling)this.nextElementSibling.style.display='block';"><span class="photo-placeholder" style="display:none;font-size:24px;">🖼</span>`
                : `<span class="photo-placeholder" style="font-size:24px;">🖼</span>`;

            let codeInfo = '';
            if (item.vendor_code && item.barcode) {
                codeInfo = `Cod: ${_esc(item.vendor_code)} • EAN: ${_esc(item.barcode)}`;
            } else if (item.vendor_code) {
                codeInfo = `Cod: ${_esc(item.vendor_code)}`;
            } else if (item.barcode) {
                codeInfo = `EAN: ${_esc(item.barcode)}`;
            }

            const colorsStr = (item.colors || []).join(', ');
            let metaBottomText = `Qtà: ${item.quantity ?? 1}`;
            if (codeInfo) {
                metaBottomText = `${codeInfo} • ${metaBottomText}`;
            }
            if (colorsStr) {
                metaBottomText = `${metaBottomText} • ${_esc(colorsStr)}`;
            }

            listHtml += `
                <div class="staging-mobile-item" data-item-id="${_esc(item.item_id)}" data-bp-id="${_esc(blueprint.id)}">
                    <div class="warehouse-row__cell--photo">
                        <div class="warehouse-row__photo">
                            ${photoHtml}
                        </div>
                    </div>
                    <div class="warehouse-row__cell--info">
                        <div class="warehouse-row__mobile-meta-top">
                            <span class="warehouse-row__mobile-brand">${_esc(brandName)}</span>
                            ${catText ? `<span class="warehouse-row__mobile-cat-divider">•</span><span class="warehouse-row__mobile-category">${_esc(catText)}</span>` : ''}
                        </div>
                        <div class="warehouse-row__title">${isUnverifiedIcon}${_esc(blueprint.article_name || 'Articolo')}${isNewBadge}</div>
                        <div class="warehouse-row__mobile-meta-bottom">
                            <span class="stock-badge stock-badge--available">${metaBottomText}</span>
                        </div>
                    </div>
                </div>
            `;
        }
    }

    listHtml += '</div>';
    return listHtml;
}

function _buildMobileStagingPanel() {
    return `
        <div id="staging-mobile-panel" class="article-mobile-panel staging-mobile-panel" aria-label="Dettaglio e Modifica Articolo Staging">
            <div class="article-mobile-panel__topbar">
                <button type="button" id="btn-staging-mobile-back" class="article-panel-btn-back" title="Torna alla lista">
                    <span class="material-symbols-rounded">arrow_back</span>
                </button>
                <h3 id="staging-mobile-title" class="article-panel-title">Dettaglio Staging</h3>
                <button type="button" id="btn-staging-mobile-delete" class="article-panel-btn-delete" title="Rimuovi Articolo">
                    <span class="material-symbols-rounded">delete</span>
                </button>
            </div>
            <div class="article-mobile-panel__body">
                <form id="form-staging-mobile" class="mobile-panel-form">
                    <!-- Photo and Meta Preview Card -->
                    <div class="mobile-art-preview" style="display: flex; gap: 14px; align-items: center; background: var(--bg-app); padding: 12px; border-radius: var(--radius-sm); border: 1px solid var(--border-color); margin-bottom: 14px;">
                        <div id="mob-staging-photo-wrap" style="width: 64px; height: 64px; border-radius: var(--radius-xs); overflow: hidden; background: var(--bg-elevated); display: flex; align-items: center; justify-content: center; flex-shrink: 0; cursor: zoom-in;">
                            <img id="mob-staging-photo" src="" alt="" style="width: 100%; height: 100%; object-fit: cover;">
                            <span id="mob-staging-photo-placeholder" style="font-size: 28px; display: none;">🖼</span>
                        </div>
                        <div style="flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 4px;">
                            <span id="mob-staging-brand" style="color: var(--accent); font-weight: 600; font-size: 13px; text-transform: uppercase;"></span>
                            <span id="mob-staging-item-meta" style="color: var(--text-secondary); font-size: 12px;"></span>
                            <div style="display: flex; gap: 6px; margin-top: 4px;">
                                <button type="button" id="mob-staging-btn-search" class="btn-photo-action" title="Cerca su Google">🔍 Cerca</button>
                                <button type="button" id="mob-staging-btn-upload" class="btn-photo-action" title="Carica Foto">📁 Carica</button>
                            </div>
                        </div>
                    </div>

                    <div class="form-group" style="display: flex; flex-direction: column; gap: 6px; margin-bottom: 12px;">
                        <label for="mob-staging-name" style="font-size: 13px; font-weight: 500; color: var(--text-secondary);">Nome Articolo *</label>
                        <input type="text" id="mob-staging-name" class="form-control" required>
                    </div>

                    <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 12px;">
                        <div class="form-group" style="display: flex; flex-direction: column; gap: 6px;">
                            <label for="mob-staging-macro-cat" style="font-size: 13px; font-weight: 500; color: var(--text-secondary);">Macro Categoria</label>
                            <select id="mob-staging-macro-cat" class="form-control category-select">
                                <option value="">Macro Categoria...</option>
                            </select>
                        </div>
                        <div class="form-group" style="display: flex; flex-direction: column; gap: 6px;">
                            <label for="mob-staging-sub-cat" style="font-size: 13px; font-weight: 500; color: var(--text-secondary);">Sotto Categoria</label>
                            <select id="mob-staging-sub-cat" class="form-control category-select">
                                <option value="">Sotto Categoria...</option>
                            </select>
                        </div>
                    </div>

                    <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 12px;">
                        <div class="form-group" style="display: flex; flex-direction: column; gap: 6px;">
                            <label for="mob-staging-vendor-code" style="font-size: 13px; font-weight: 500; color: var(--text-secondary);">Codice Fornitore</label>
                            <input type="text" id="mob-staging-vendor-code" class="form-control" placeholder="Es. HWVG87...">
                        </div>
                        <div class="form-group" style="display: flex; flex-direction: column; gap: 6px;">
                            <label for="mob-staging-qty" style="font-size: 13px; font-weight: 500; color: var(--text-secondary);">Quantità</label>
                            <input type="number" id="mob-staging-qty" class="form-control" min="1" value="1">
                        </div>
                    </div>

                    <div class="form-group edit-barcodes-section" style="display: flex; flex-direction: column; gap: 6px; margin-bottom: 12px;">
                        <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap;">
                            <label id="mob-staging-barcode-label" style="font-size: 13px; font-weight: 500; color: var(--text-secondary);">Barcode Pezzi (EAN)</label>
                            <div style="display: flex; align-items: center; gap: 8px;">
                                <button type="button" id="btn-mob-staging-apply-all" class="btn-secondary" style="display: none; padding: 3px 8px; font-size: 11px;">
                                    Applica a tutti
                                </button>
                                <span id="mob-staging-barcode-count" style="font-size: 11px; color: var(--text-muted); font-weight: 500;">1 pezzo</span>
                            </div>
                        </div>
                        <div class="edit-barcodes-table-wrap">
                            <table class="edit-barcodes-table">
                                <tbody id="mob-staging-barcodes-tbody"></tbody>
                            </table>
                        </div>
                    </div>

                    <div class="form-group" style="display: flex; flex-direction: column; gap: 6px; margin-bottom: 12px;">
                        <label for="mob-staging-colors" style="font-size: 13px; font-weight: 500; color: var(--text-secondary);">Colori (separati da virgola)</label>
                        <input type="text" id="mob-staging-colors" class="form-control" placeholder="Es. Nero, Cognac">
                    </div>

                    <div class="form-group" style="display: flex; flex-direction: column; gap: 6px; margin-bottom: 12px;">
                        <label for="mob-staging-desc" style="font-size: 13px; font-weight: 500; color: var(--text-secondary);">Descrizione Breve</label>
                        <textarea id="mob-staging-desc" class="form-control" rows="2" placeholder="Descrizione breve..."></textarea>
                    </div>

                    <div class="form-group" style="display: flex; flex-direction: column; gap: 6px; margin-bottom: 12px;">
                        <label for="mob-staging-ext-desc" style="font-size: 13px; font-weight: 500; color: var(--text-secondary);">Descrizione Estesa</label>
                        <textarea id="mob-staging-ext-desc" class="form-control" rows="3" placeholder="Descrizione estesa..."></textarea>
                    </div>

                    <div class="form-group" style="display: flex; flex-direction: column; gap: 6px; margin-bottom: 12px;">
                        <label for="mob-staging-tags" style="font-size: 13px; font-weight: 500; color: var(--text-secondary);">Tags (separati da virgola)</label>
                        <input type="text" id="mob-staging-tags" class="form-control" placeholder="Es. borsa, tracolla">
                    </div>

                    <div class="form-group" style="display: flex; flex-direction: column; gap: 6px; margin-bottom: 12px;">
                        <label for="mob-staging-materials" style="font-size: 13px; font-weight: 500; color: var(--text-secondary);">Materiali (separati da virgola)</label>
                        <input type="text" id="mob-staging-materials" class="form-control" placeholder="Es. ecopelle, metallo">
                    </div>

                    <button type="submit" id="btn-save-staging-mobile" class="btn-primary" style="margin-top: 14px; margin-bottom: 24px; padding: 12px; width: 100%; font-weight: 600;">
                        Salva Modifiche
                    </button>
                </form>
            </div>
        </div>
    `;
}

function _groupByBlueprint(data) {
    const map = new Map();
    const bpMap = {};
    for (const bp of (data?.blueprints || [])) bpMap[bp.id] = bp;
    for (const item of (data?.items || [])) {
        const bpId = item.article_blueprint_id;
        if (!map.has(bpId)) map.set(bpId, { blueprint: bpMap[bpId] || { id: bpId, article_name: 'Blueprint ' + bpId.slice(0, 8), description: '', tags: [], materials: [] }, items: [] });
        map.get(bpId).items.push(item);
    }
    return map;
}

function _buildBlueprintCard(bp, items, photoProposals) {
    const isNew = bp.is_new ? '<span class="badge-new">Nuovo</span>' : '';
    const unverifiedWebIcon = bp.web_search_unverified
        ? `<span class="unverified-web-wrap" tabindex="0"><span class="material-symbols-rounded unverified-web-icon" aria-label="Dati non confermati da ricerca web">warning</span><span class="unverified-web-tooltip" role="tooltip">Attenzione: i dati per questo articolo non sono confermati da una ricerca sul web e necessitano di una revisione manuale.</span></span>`
        : '';

    const photoHtml = _buildPhotoCarousel(bp.id, items, photoProposals);

    const tagsHtml = (bp.tags || []).map(t => `
        <span class="chip-tag">
            <span class="tag-text editable" data-entity="blueprint" data-id="${_esc(bp.id)}" data-field="tags" data-original-tag="${_esc(t)}">${_esc(t)}</span>
            <button class="btn-remove-tag" data-bp-id="${_esc(bp.id)}" data-tag="${_esc(t)}">✕</button>
        </span>
    `).join('');

    const { catDesc, subCatDesc, hasHierarchy } = _resolveBlueprintCategoryLabels(bp);
    const catOpts = _buildMacroOptionsHtml(catDesc, hasHierarchy);
    const subCatOpts = _buildSubCatOptionsHtml(catDesc, subCatDesc, hasHierarchy);

    return `
    <div class="blueprint-card" data-bp-id="${_esc(bp.id)}">
        <div class="blueprint-card__row-top">
            ${photoHtml}
            <div class="blueprint-card__info-col">
                <div><span class="chip chip--small">${_esc(_stagingData?.brand_name || 'Brand')}</span></div>
                <div class="blueprint-card__name">
                    ${unverifiedWebIcon}<span class="editable" data-entity="blueprint" data-id="${_esc(bp.id)}" data-field="article_name">${_esc(bp.article_name || '')}</span>${isNew}
                </div>
                <div class="blueprint-card__categories">
                    <select class="category-select sel-macro-cat" data-bp-id="${_esc(bp.id)}" ${!hasHierarchy ? 'disabled' : ''} title="Macro Categoria">
                        <option value="">Macro Categoria...</option>
                        ${catOpts}
                    </select>
                    <select class="category-select sel-sub-cat" data-bp-id="${_esc(bp.id)}" ${!hasHierarchy ? 'disabled' : ''} title="Sotto Categoria">
                        <option value="">Sotto Categoria...</option>
                        ${subCatOpts}
                    </select>
                </div>
                <div class="blueprint-card__desc">
                    <span class="editable" data-entity="blueprint" data-id="${_esc(bp.id)}" data-field="description">${_esc(bp.description || '')}</span>
                </div>
                <div class="blueprint-card__ext-desc">
                    <span class="editable" data-entity="blueprint" data-id="${_esc(bp.id)}" data-field="extended_description">${_esc(bp.extended_description || '')}</span>
                </div>
                <div class="blueprint-card__meta">
                    ${tagsHtml}
                    <span class="editable chip-tag" data-entity="blueprint" data-id="${_esc(bp.id)}" data-field="tags" style="background:transparent;border:1px dashed var(--border-color);padding:2px 8px;cursor:pointer;">+ Tag</span>
                </div>
            </div>
        </div>
        <div class="blueprint-card__row-bottom">
            ${_buildItemsTable(items, photoProposals, bp)}
        </div>
    </div>`;
}

function _buildItemsTable(items, photoProposals, bp) {
    const brandHasEan = _getBrandHasEan();
    const isSingleItem = _isSingleItemJob();
    let rows = items.map(item => {
        const colors = (item.colors || []).join(', ');
        const materials = (item.materials || bp.materials || []).join(', ');
        const qty = Math.max(1, parseInt(item.quantity ?? 1, 10) || 1);
        const pieceBarcodes = _getItemBarcodesArray(item);

        const barcodeInputsHtml = pieceBarcodes.map((bc, idx) => {
            const isMissingRequired = isSingleItem && brandHasEan && !bc;
            const borderStyle = isMissingRequired ? 'border-color: var(--error);' : 'border-color: var(--border-color);';
            return `
                <div style="display: flex; align-items: center; gap: 6px;">
                    ${qty > 1 ? `<span style="font-size: 11px; color: var(--text-muted); min-width: 22px;">#${idx + 1}</span>` : ''}
                    <input
                        type="text"
                        class="staging-piece-barcode-input"
                        data-item-id="${_esc(item.item_id)}"
                        data-piece-idx="${idx}"
                        value="${_esc(bc)}"
                        placeholder="${brandHasEan ? 'Barcode / EAN *' : 'Barcode / EAN'}"
                        style="flex: 1; min-width: 135px; padding: 4px 7px; border-radius: var(--radius-xs); border: 1px solid; ${borderStyle} background: var(--bg-app); color: var(--text-primary); font-size: 12px;"
                    >
                </div>
            `;
        }).join('');

        const applyAllHtml = qty > 1
            ? `<div style="display: flex; justify-content: flex-end; margin-top: 2px;">
                   <button type="button" class="btn-secondary btn-staging-apply-all-barcodes" data-item-id="${_esc(item.item_id)}" style="padding: 2px 7px; font-size: 11px;" title="Copia il primo barcode compilato in tutte le righe">
                       Applica a tutti
                   </button>
               </div>`
            : '';

        return `
        <tr data-item-id="${_esc(item.item_id)}">
            <td><span class="editable" data-entity="item" data-id="${_esc(item.item_id)}" data-field="vendor_code">${_esc(item.vendor_code || '')}</span></td>
            <td style="padding: 6px 8px;">
                <div style="display: flex; flex-direction: column; gap: 4px;">
                    ${barcodeInputsHtml}
                    ${applyAllHtml}
                </div>
            </td>
            <td style="padding: 4px 8px; width: 85px;"><input type="number" min="1" class="staging-qty-input" data-item-id="${_esc(item.item_id)}" value="${_esc(String(qty))}" style="width: 65px; padding: 4px 6px; text-align: center; border-radius: var(--radius-xs); border: 1px solid var(--border-color); background: var(--bg-app); color: var(--text-primary); font-size: 13px; font-weight: 600;"></td>
            <td><span class="editable" data-entity="item" data-id="${_esc(item.item_id)}" data-field="colors">${_esc(colors)}</span></td>
            <td><span class="editable" data-entity="blueprint" data-id="${_esc(bp.id)}" data-field="materials">${_esc(materials)}</span></td>
        </tr>
        `;
    }).join('');

    return `
    <table class="items-table">
        <thead><tr>
            <th>Codice</th><th>Barcode${isSingleItem && brandHasEan ? ' *' : ''}</th><th style="width: 85px;">Qtà</th><th>Colori</th><th>Materiali</th>
        </tr></thead>
        <tbody>${rows}</tbody>
    </table>`;
}

function _findProposal(photoProposals, itemId) {
    if (!photoProposals) return null;
    if (Array.isArray(photoProposals)) {
        return photoProposals.find(p => p.item_id === itemId) || null;
    }
    if (photoProposals[itemId]) return photoProposals[itemId];
    for (const val of Object.values(photoProposals)) {
        if (Array.isArray(val)) {
            const found = val.find(p => p.item_id === itemId);
            if (found) return found;
        }
    }
    return null;
}

function _getPhotoSearchQuery(bpId, item, proposal) {
    if (proposal && proposal.search_query) {
        return proposal.search_query;
    }
    if (proposal && Array.isArray(proposal._photo_search_ctx) && proposal._photo_search_ctx.length > 0) {
        for (let i = proposal._photo_search_ctx.length - 1; i >= 0; i--) {
            const msg = proposal._photo_search_ctx[i];
            if (msg.role === 'model' && msg.content) {
                return msg.content.trim();
            }
        }
    }
    // Fallback: construct query from staging data
    const bp = _stagingData?.blueprints?.find(b => b.id === bpId);
    const brand = _stagingData?.brand_name || '';
    const article = bp?.article_name || '';
    const vendorCode = item?.vendor_code || '';
    const colors = (item?.colors || []).join(' ');
    const parts = [brand, article, vendorCode, colors, 'packshot'].filter(Boolean);
    return parts.join(' ').trim();
}

function _buildPhotoCarousel(bpId, items, photoProposals) {
    if (!items || items.length === 0) {
        return `<div class="blueprint-card__photo-col"><div class="photo-placeholder" style="display:flex;align-items:center;justify-content:center;color:var(--text-muted);font-size:32px;">🖼</div></div>`;
    }

    let currentIndex = _activePhotoIndices[bpId] || 0;
    if (currentIndex >= items.length) currentIndex = 0;

    const currentItem = items[currentIndex];
    const proposal = _findProposal(photoProposals, currentItem.item_id) || {};
    const url = proposal.url || proposal.photo_url || null;
    const searchQuery = _getPhotoSearchQuery(bpId, currentItem, proposal);

    const imgHtml = url
        ? `<img src="${_esc(url)}" alt="foto" onerror="this.style.display='none'" onclick="window._openImageModal(this.src)">`
        : `<div class="photo-placeholder" style="display:flex;align-items:center;justify-content:center;color:var(--text-muted);font-size:32px;">🖼</div>`;

    const colorsStr = (currentItem.colors || []).join(', ');
    const colorLabel = colorsStr || 'Nessun colore';

    let navHtml = '';
    if (items.length > 1) {
        navHtml = `
            <div class="photo-carousel-nav" style="display:flex;justify-content:space-between;align-items:center;margin-top:8px;">
                <button class="btn-prev-photo" data-bp-id="${_esc(bpId)}" style="background:var(--bg-elevated);border:1px solid var(--border-color);border-radius:4px;cursor:pointer;padding:2px 8px;color:var(--text-primary);">◀</button>
                <span style="font-size:12px;font-weight:600;color:var(--text-secondary);text-align:center;flex:1;">${_esc(colorLabel)}<br><span style="font-weight:normal;">(${currentIndex + 1}/${items.length})</span></span>
                <button class="btn-next-photo" data-bp-id="${_esc(bpId)}" style="background:var(--bg-elevated);border:1px solid var(--border-color);border-radius:4px;cursor:pointer;padding:2px 8px;color:var(--text-primary);">▶</button>
            </div>
        `;
    }

    return `
    <div class="blueprint-card__photo-col" style="display:flex;flex-direction:column;align-self:flex-start;">
        ${imgHtml}
        ${navHtml}
        <button type="button" class="btn-search-photo" data-item-id="${_esc(currentItem.item_id)}" data-search-query="${_esc(searchQuery)}" data-job-id="${_esc(_jobId)}" title="Cerca su Google">🔍 Cerca</button>
        <button type="button" class="btn-upload-photo" data-item-id="${_esc(currentItem.item_id)}" data-job-id="${_esc(_jobId)}" title="Carica foto dal dispositivo">📁 Carica Foto</button>
    </div>`;
}

// Global modal function (unified lightbox from image_modal.js)
window._openImageModal = openImageModal;

// ---- Event listeners ----

function _attachListeners() {
    const content = document.getElementById('staging-content');
    if (!content) return;

    // Click-to-edit
    content.querySelectorAll('.editable').forEach(el => {
        el.addEventListener('click', _startEdit);
    });

    // Staging per-piece barcode inputs
    content.querySelectorAll('.staging-piece-barcode-input').forEach(input => {
        input.addEventListener('input', () => {
            input.style.borderColor = 'var(--border-color)';
        });
        input.addEventListener('change', (e) => {
            const itemId = e.target.dataset.itemId;
            const it = _stagingData.items.find(i => i.item_id === itemId);
            if (!it) return;
            const allInputs = Array.from(
                content.querySelectorAll(`.staging-piece-barcode-input[data-item-id="${CSS.escape(itemId)}"]`)
            );
            const cleanedList = allInputs.map(inp => {
                const c = (inp.value || '').replace(/\s+/g, '');
                inp.value = c;
                return c || null;
            });
            const primaryBc = cleanedList.find(Boolean) || '';
            it.barcodes = cleanedList;
            it.barcode = primaryBc;
            _enqueueUpdate('item', itemId, 'barcodes', cleanedList);
            _enqueueUpdate('item', itemId, 'barcode', primaryBc);
            _syncFooterActionBtn();
        });
    });

    // Apply first barcode to all rows of an item in desktop Staging
    content.querySelectorAll('.btn-staging-apply-all-barcodes').forEach(btn => {
        btn.addEventListener('click', (e) => {
            const itemId = e.currentTarget.dataset.itemId;
            const it = _stagingData.items.find(i => i.item_id === itemId);
            if (!it) return;
            const curList = _getItemBarcodesArray(it).map(b => b.replace(/\s+/g, ''));
            const sourceBc = curList.find(Boolean) || '';
            if (!sourceBc) {
                addMessage('⚠️ Inserisci prima un barcode in almeno una riga per copiarlo su tutte.', 'error');
                return;
            }
            const qty = Math.max(1, parseInt(it.quantity ?? 1, 10) || 1);
            const filled = Array(qty).fill(sourceBc);
            it.barcodes = filled;
            it.barcode = sourceBc;
            _enqueueUpdate('item', itemId, 'barcodes', filled);
            _enqueueUpdate('item', itemId, 'barcode', sourceBc);
            _render();
        });
    });

    // Staging quantity input
    content.querySelectorAll('.staging-qty-input').forEach(input => {
        input.addEventListener('change', (e) => {
            const itemId = e.target.dataset.itemId;
            const newQty = Math.max(1, parseInt(e.target.value, 10) || 1);
            e.target.value = newQty;
            const it = _stagingData.items.find(i => i.item_id === itemId);
            if (it && it.quantity !== newQty) {
                const curList = _getItemBarcodesArray(it);
                while (curList.length < newQty) curList.push(''); // Nessun prefill automatico
                if (curList.length > newQty) curList.length = newQty;
                const normalizedBcs = curList.map(b => (b || '').replace(/\s+/g, '') || null);
                const primaryBc = normalizedBcs.find(Boolean) || '';
                it.quantity = newQty;
                it.barcodes = normalizedBcs;
                it.barcode = primaryBc;
                _enqueueUpdate('item', itemId, 'quantity', newQty);
                _enqueueUpdate('item', itemId, 'barcodes', normalizedBcs);
                _enqueueUpdate('item', itemId, 'barcode', primaryBc);
                _render();
            }
        });
    });

    // Delete tag
    content.querySelectorAll('.btn-remove-tag').forEach(btn => {
        btn.addEventListener('click', _handleRemoveTag);
    });

    // Category changes
    content.querySelectorAll('.sel-macro-cat').forEach(sel => {
        sel.addEventListener('change', _handleMacroCatChange);
    });
    content.querySelectorAll('.sel-sub-cat').forEach(sel => {
        sel.addEventListener('change', _handleSubCatChange);
    });

    // Photo search and upload
    content.querySelectorAll('.btn-upload-photo').forEach(btn => {
        btn.addEventListener('click', _handleUploadPhoto);
    });
    content.querySelectorAll('.btn-search-photo').forEach(btn => {
        btn.addEventListener('click', _handleSearchPhoto);
    });

    // Carousel nav
    content.querySelectorAll('.btn-prev-photo').forEach(btn => {
        btn.addEventListener('click', (e) => {
            const bpId = e.currentTarget.dataset.bpId;
            const items = _stagingData.items.filter(i => i.article_blueprint_id === bpId);
            const len = items.length;
            if (len === 0) return;
            if (!_activePhotoIndices[bpId]) _activePhotoIndices[bpId] = 0;
            _activePhotoIndices[bpId] = (_activePhotoIndices[bpId] - 1 + len) % len;
            _render();
        });
    });
    content.querySelectorAll('.btn-next-photo').forEach(btn => {
        btn.addEventListener('click', (e) => {
            const bpId = e.currentTarget.dataset.bpId;
            const items = _stagingData.items.filter(i => i.article_blueprint_id === bpId);
            const len = items.length;
            if (len === 0) return;
            if (!_activePhotoIndices[bpId]) _activePhotoIndices[bpId] = 0;
            _activePhotoIndices[bpId] = (_activePhotoIndices[bpId] + 1) % len;
            _render();
        });
    });

    _attachMobileListeners(getDetailPanel());
}

function _attachMobileListeners(panel) {
    if (!panel) return;

    // Mobile staging list rows click -> open mobile panel
    panel.querySelectorAll('.staging-mobile-item').forEach(row => {
        row.addEventListener('click', () => {
            const itemId = row.dataset.itemId;
            const bpId = row.dataset.bpId;
            const bp = _stagingData?.blueprints?.find(b => b.id === bpId);
            const item = _stagingData?.items?.find(i => i.item_id === itemId);
            if (bp && item) {
                openStagingMobilePanel(bp, item);
            }
        });
    });

    // Mobile panel back button
    const backBtn = panel.querySelector('#btn-staging-mobile-back');
    if (backBtn) backBtn.addEventListener('click', closeStagingMobilePanel);

    // Mobile panel delete button
    const deleteBtn = panel.querySelector('#btn-staging-mobile-delete');
    if (deleteBtn) deleteBtn.addEventListener('click', _handleMobileDelete);

    // Mobile panel form submit
    const form = panel.querySelector('#form-staging-mobile');
    if (form) form.addEventListener('submit', _handleMobileSave);

    // Mobile panel photo actions
    const btnUpload = panel.querySelector('#mob-staging-btn-upload');
    if (btnUpload) btnUpload.addEventListener('click', _handleUploadPhoto);

    const btnSearch = panel.querySelector('#mob-staging-btn-search');
    if (btnSearch) btnSearch.addEventListener('click', _handleSearchPhotoMobile);

    // Mobile panel barcode scanner (per-row target)
    setupBarcodeScanner({
        cameraInputId: 'mob-staging-barcode-camera-input',
        triggerBtnIds: [],
        onSuccess: (barcode) => {
            const targetInput = _activeMobStagingScanInput || panel.querySelector('.mob-staging-piece-barcode');
            if (targetInput) {
                targetInput.value = barcode;
                targetInput.style.borderColor = '';
                targetInput.dispatchEvent(new Event('input', { bubbles: true }));
            }
            _activeMobStagingScanInput = null;
        },
        onError: () => {
            _activeMobStagingScanInput = null;
        },
        showToastFn: (msg, type) => {
            addMessage(msg, type === 'error' ? 'error' : 'system');
        }
    });

    const mobQtyInput = panel.querySelector('#mob-staging-qty');
    if (mobQtyInput) {
        const syncMobRows = () => {
            const targetQty = Math.max(1, Math.min(500, parseInt(mobQtyInput.value, 10) || 1));
            const curVals = _readMobStagingBarcodeRows();
            while (curVals.length < targetQty) curVals.push(''); // Nessun prefill automatico
            if (curVals.length > targetQty) curVals.length = targetQty;
            _renderMobStagingBarcodeRows(curVals);
        };
        mobQtyInput.addEventListener('input', syncMobRows);
        mobQtyInput.addEventListener('change', () => {
            const parsed = parseInt(mobQtyInput.value, 10);
            if (isNaN(parsed) || parsed < 1) mobQtyInput.value = '1';
            syncMobRows();
        });
    }

    const mobApplyAllBtn = panel.querySelector('#btn-mob-staging-apply-all');
    if (mobApplyAllBtn) {
        mobApplyAllBtn.addEventListener('click', () => {
            const curVals = _readMobStagingBarcodeRows().map(v => v.replace(/\s+/g, ''));
            const sourceBc = curVals.find(Boolean) || '';
            if (!sourceBc) {
                addMessage('⚠️ Inserisci prima un barcode in almeno una riga per copiarlo su tutte.', 'error');
                return;
            }
            _renderMobStagingBarcodeRows(curVals.map(() => sourceBc));
        });
    }
}

function _readMobStagingBarcodeRows() {
    const tbody = document.getElementById('mob-staging-barcodes-tbody');
    if (!tbody) return [];
    return Array.from(tbody.querySelectorAll('.mob-staging-piece-barcode')).map(inp => inp.value || '');
}

function _renderMobStagingBarcodeRows(values) {
    const tbody = document.getElementById('mob-staging-barcodes-tbody');
    const countEl = document.getElementById('mob-staging-barcode-count');
    const applyAllBtn = document.getElementById('btn-mob-staging-apply-all');
    const labelEl = document.getElementById('mob-staging-barcode-label');
    if (!tbody) return;

    const rows = values.length > 0 ? values : [''];
    const brandHasEan = _getBrandHasEan();
    const isSingleItem = _isSingleItemJob();
    if (labelEl) {
        labelEl.textContent = (isSingleItem && brandHasEan) ? 'Barcode Pezzi (EAN) *' : 'Barcode Pezzi (EAN)';
    }
    if (countEl) {
        countEl.textContent = rows.length === 1 ? '1 pezzo' : `${rows.length} pezzi`;
    }
    if (applyAllBtn) {
        applyAllBtn.style.display = rows.length > 1 ? 'inline-flex' : 'none';
    }

    tbody.innerHTML = rows.map((val, idx) => `
        <tr class="edit-barcode-row" data-piece-idx="${idx}">
            <td style="width: 76px;">
                <span class="edit-barcode-piece-label">Pezzo #${idx + 1}</span>
            </td>
            <td>
                <input
                    ${idx === 0 ? 'id="mob-staging-barcode"' : ''}
                    type="text"
                    class="form-control edit-piece-barcode mob-staging-piece-barcode"
                    value="${_esc(val)}"
                    placeholder="Es. 800000..."
                >
            </td>
            <td style="width: 44px; text-align: center;">
                <button ${idx === 0 ? 'id="btn-scan-mob-staging-barcode"' : ''} type="button" class="btn-scan-field btn-scan-mob-staging-piece" title="Scansiona barcode con fotocamera" style="padding: 4px 8px;">
                    <span class="material-symbols-rounded" style="font-size: 16px;">photo_camera</span>
                </button>
            </td>
        </tr>
    `).join('');

    tbody.querySelectorAll('.mob-staging-piece-barcode').forEach(inp => {
        inp.addEventListener('input', () => {
            inp.style.borderColor = '';
        });
    });

    tbody.querySelectorAll('.btn-scan-mob-staging-piece').forEach(btn => {
        btn.addEventListener('click', (e) => {
            e.preventDefault();
            const row = btn.closest('.edit-barcode-row');
            _activeMobStagingScanInput = row ? row.querySelector('.mob-staging-piece-barcode') : null;
            const camInput = document.getElementById('mob-staging-barcode-camera-input');
            if (camInput) {
                camInput.value = '';
                camInput.click();
            }
        });
    });
}

export function openStagingMobilePanel(bp, item) {
    _currentMobileBp = bp;
    _currentMobileItem = item;
    const panel = getDetailPanel();
    const mobilePanel = document.getElementById('staging-mobile-panel');
    if (!panel || !mobilePanel) return;

    // 1. Photo and preview
    const photoProposals = _stagingData?.photo_proposals || {};
    const proposal = _findProposal(photoProposals, item.item_id);
    const photoUrl = proposal?.url || proposal?.photo_url || null;
    const searchQuery = _getPhotoSearchQuery(bp.id, item, proposal);

    const photoImg = document.getElementById('mob-staging-photo');
    const photoPlaceholder = document.getElementById('mob-staging-photo-placeholder');
    const photoWrap = document.getElementById('mob-staging-photo-wrap');

    if (photoImg && photoPlaceholder) {
        if (photoUrl) {
            photoImg.src = photoUrl;
            photoImg.style.display = 'block';
            photoPlaceholder.style.display = 'none';
            if (photoWrap) {
                photoWrap.onclick = () => window._openImageModal(photoUrl);
            }
        } else {
            photoImg.src = '';
            photoImg.style.display = 'none';
            photoPlaceholder.style.display = 'block';
            if (photoWrap) photoWrap.onclick = null;
        }
    }

    const brandEl = document.getElementById('mob-staging-brand');
    if (brandEl) brandEl.textContent = _stagingData?.brand_name || 'Brand';

    const itemMetaEl = document.getElementById('mob-staging-item-meta');
    if (itemMetaEl) {
        const parts = [];
        if (item.vendor_code) parts.push(`Cod: ${item.vendor_code}`);
        if (item.barcode) parts.push(`EAN: ${item.barcode}`);
        parts.push(`Qtà: ${item.quantity ?? 1}`);
        itemMetaEl.textContent = parts.join(' • ');
    }

    const btnUpload = document.getElementById('mob-staging-btn-upload');
    if (btnUpload) {
        btnUpload.dataset.itemId = item.item_id;
        btnUpload.dataset.jobId = _jobId;
    }
    const btnSearch = document.getElementById('mob-staging-btn-search');
    if (btnSearch) {
        btnSearch.dataset.itemId = item.item_id;
        btnSearch.dataset.jobId = _jobId;
        btnSearch.dataset.searchQuery = searchQuery;
    }

    // 2. Categories
    const macroCatSelect = document.getElementById('mob-staging-macro-cat');
    const subCatSelect = document.getElementById('mob-staging-sub-cat');
    const { catDesc: currentMacro, subCatDesc: currentSub, hasHierarchy } = _resolveBlueprintCategoryLabels(bp);

    if (macroCatSelect) {
        macroCatSelect.innerHTML = '<option value="">Macro Categoria...</option>' + _buildMacroOptionsHtml(currentMacro, hasHierarchy);
    }

    function _updateSubCatDropdown(selectedMacro, selectedSub) {
        if (!subCatSelect) return;
        subCatSelect.innerHTML = '<option value="">Sotto Categoria...</option>' + _buildSubCatOptionsHtml(selectedMacro, selectedSub, hasHierarchy);
    }

    _updateSubCatDropdown(currentMacro, currentSub);

    if (macroCatSelect) {
        macroCatSelect.onchange = () => {
            _updateSubCatDropdown(macroCatSelect.value, '');
        };
    }

    // 3. Inputs
    const nameInput = document.getElementById('mob-staging-name');
    if (nameInput) nameInput.value = bp.article_name || '';

    const vendorInput = document.getElementById('mob-staging-vendor-code');
    if (vendorInput) vendorInput.value = item.vendor_code || '';

    const qtyInput = document.getElementById('mob-staging-qty');
    if (qtyInput) qtyInput.value = item.quantity ?? 1;

    _renderMobStagingBarcodeRows(_getItemBarcodesArray(item));

    const colorsInput = document.getElementById('mob-staging-colors');
    if (colorsInput) colorsInput.value = (item.colors || []).join(', ');

    const descInput = document.getElementById('mob-staging-desc');
    if (descInput) descInput.value = bp.description || '';

    const extDescInput = document.getElementById('mob-staging-ext-desc');
    if (extDescInput) extDescInput.value = bp.extended_description || '';

    const tagsInput = document.getElementById('mob-staging-tags');
    if (tagsInput) tagsInput.value = (bp.tags || []).join(', ');

    const materialsInput = document.getElementById('mob-staging-materials');
    if (materialsInput) materialsInput.value = (bp.materials || item.materials || []).join(', ');

    // 4. Slide in panel
    panel.classList.add('mobile-staging-panel-open');
}

export function closeStagingMobilePanel() {
    const panel = getDetailPanel();
    if (panel) panel.classList.remove('mobile-staging-panel-open');
    _currentMobileBp = null;
    _currentMobileItem = null;
}

function _handleMobileDelete(e) {
    if (e) e.preventDefault();
    if (!_currentMobileItem || !_currentMobileBp) return;

    if (!confirm('Rimuovere questo articolo dallo staging?')) return;

    const itemId = _currentMobileItem.item_id;
    const bpId = _currentMobileBp.id;

    _enqueueDelete(itemId);

    // Remove item from local staging data
    _stagingData.items = (_stagingData.items || []).filter(i => i.item_id !== itemId);
    const hasRemaining = (_stagingData.items || []).some(i => i.article_blueprint_id === bpId);
    if (!hasRemaining) {
        _stagingData.blueprints = (_stagingData.blueprints || []).filter(b => b.id !== bpId);
    }

    closeStagingMobilePanel();
    _render();
    addMessage('Articolo rimosso dallo staging.', 'system');
}

function _handleMobileSave(e) {
    if (e) e.preventDefault();
    if (!_currentMobileItem || !_currentMobileBp) return;

    const bp = _currentMobileBp;
    const item = _currentMobileItem;

    const nameInput = document.getElementById('mob-staging-name');
    const macroCatSelect = document.getElementById('mob-staging-macro-cat');
    const subCatSelect = document.getElementById('mob-staging-sub-cat');
    const vendorInput = document.getElementById('mob-staging-vendor-code');
    const qtyInput = document.getElementById('mob-staging-qty');
    const colorsInput = document.getElementById('mob-staging-colors');
    const descInput = document.getElementById('mob-staging-desc');
    const extDescInput = document.getElementById('mob-staging-ext-desc');
    const tagsInput = document.getElementById('mob-staging-tags');
    const materialsInput = document.getElementById('mob-staging-materials');

    const newName = nameInput ? nameInput.value.trim() : '';
    const newMacroCat = macroCatSelect ? macroCatSelect.value.trim() : '';
    const newSubCat = subCatSelect ? subCatSelect.value.trim() : '';
    const newVendor = vendorInput ? vendorInput.value.trim() : '';
    const newQty = qtyInput ? Math.max(1, parseInt(qtyInput.value, 10) || 1) : 1;

    const mobBarcodeInputs = Array.from(
        document.querySelectorAll('#mob-staging-barcodes-tbody .mob-staging-piece-barcode')
    );
    const cleanedMobBarcodes = mobBarcodeInputs.map(inp => {
        const c = (inp.value || '').replace(/\s+/g, '');
        inp.value = c;
        inp.style.borderColor = '';
        return c;
    });
    while (cleanedMobBarcodes.length < newQty) cleanedMobBarcodes.push('');
    if (cleanedMobBarcodes.length > newQty) cleanedMobBarcodes.length = newQty;

    if (_isSingleItemJob() && _getBrandHasEan()) {
        let missing = 0;
        mobBarcodeInputs.forEach((inp, idx) => {
            if (!cleanedMobBarcodes[idx]) {
                inp.style.borderColor = 'var(--error)';
                missing++;
            }
        });
        if (missing > 0 || cleanedMobBarcodes.some(b => !b)) {
            addMessage(`⚠️ Inserisci il codice Barcode / EAN per tutti i ${newQty} pezzi.`, 'error');
            return;
        }
    }

    const normalizedMobBarcodes = cleanedMobBarcodes.map(b => b || null);
    const newBarcode = normalizedMobBarcodes.find(Boolean) || '';
    const newColors = colorsInput ? colorsInput.value.split(',').map(s => s.trim().toLowerCase()).filter(Boolean) : [];
    const newDesc = descInput ? descInput.value.trim() : '';
    const newExtDesc = extDescInput ? extDescInput.value.trim() : '';
    const newTags = tagsInput ? tagsInput.value.split(',').map(s => s.trim().toLowerCase()).filter(Boolean) : [];
    const newMaterials = materialsInput ? materialsInput.value.split(',').map(s => s.trim().toLowerCase()).filter(Boolean) : [];

    // Check Blueprint modifications
    if (newName && newName !== (bp.article_name || '')) {
        bp.article_name = newName;
        _enqueueUpdate('blueprint', bp.id, 'article_name', newName);
    }

    const curMacro = _extractCatLabel(bp.category);
    const curSub = _extractCatLabel(bp.sub_category);
    if (newMacroCat !== curMacro) {
        bp.category = newMacroCat ? { description: newMacroCat } : null;
        _enqueueUpdate('blueprint', bp.id, 'category', bp.category);
    }
    if (newSubCat !== curSub) {
        bp.sub_category = newSubCat ? { description: newSubCat } : null;
        _enqueueUpdate('blueprint', bp.id, 'sub_category', bp.sub_category);
    }

    if (newDesc !== (bp.description || '')) {
        bp.description = newDesc;
        _enqueueUpdate('blueprint', bp.id, 'description', newDesc);
    }

    if (newExtDesc !== (bp.extended_description || '')) {
        bp.extended_description = newExtDesc;
        _enqueueUpdate('blueprint', bp.id, 'extended_description', newExtDesc);
    }

    const curTagsStr = (bp.tags || []).join(',');
    const newTagsStr = newTags.join(',');
    if (newTagsStr !== curTagsStr) {
        bp.tags = newTags;
        _enqueueUpdate('blueprint', bp.id, 'tags', newTags);
    }

    const curMaterialsStr = (bp.materials || []).join(',');
    const newMaterialsStr = newMaterials.join(',');
    if (newMaterialsStr !== curMaterialsStr) {
        bp.materials = newMaterials;
        _enqueueUpdate('blueprint', bp.id, 'materials', newMaterials);
    }

    // Check Item modifications
    if (newVendor !== (item.vendor_code || '')) {
        item.vendor_code = newVendor;
        _enqueueUpdate('item', item.item_id, 'vendor_code', newVendor);
    }

    const prevBarcodesJson = JSON.stringify(item.barcodes || null);
    const nextBarcodesJson = JSON.stringify(normalizedMobBarcodes);
    if (nextBarcodesJson !== prevBarcodesJson || newBarcode !== (item.barcode || '')) {
        item.barcodes = normalizedMobBarcodes;
        item.barcode = newBarcode;
        _enqueueUpdate('item', item.item_id, 'barcodes', normalizedMobBarcodes);
        _enqueueUpdate('item', item.item_id, 'barcode', newBarcode);
    }

    if (newQty !== (item.quantity ?? 1)) {
        item.quantity = newQty;
        _enqueueUpdate('item', item.item_id, 'quantity', newQty);
    }

    const curColorsStr = (item.colors || []).join(',');
    const newColorsStr = newColors.join(',');
    if (newColorsStr !== curColorsStr) {
        item.colors = newColors;
        _enqueueUpdate('item', item.item_id, 'colors', newColors);
    }

    closeStagingMobilePanel();
    _render();
}

function _handleRemoveTag(e) {
    const bpId = e.currentTarget.dataset.bpId;
    const tagToRemove = e.currentTarget.dataset.tag;
    const bp = _stagingData.blueprints.find(b => b.id === bpId);
    if (bp) {
        bp.tags = bp.tags.filter(t => t !== tagToRemove);
        _enqueueUpdate('blueprint', bpId, 'tags', bp.tags);
        _render(); // re-render to update UI
    }
}

function _handleMacroCatChange(e) {
    const sel = e.currentTarget;
    const bpId = sel.dataset.bpId;
    const val = sel.value;

    // Reset sub category
    _enqueueUpdate('blueprint', bpId, 'category', val ? { description: val } : null);
    _enqueueUpdate('blueprint', bpId, 'sub_category', null);

    // Update local data
    const bp = _stagingData.blueprints.find(b => b.id === bpId);
    if (bp) {
        bp.category = val ? { description: val } : null;
        bp.sub_category = null;
    }

    _render();
}

function _handleSubCatChange(e) {
    const sel = e.currentTarget;
    const bpId = sel.dataset.bpId;
    const val = sel.value;

    _enqueueUpdate('blueprint', bpId, 'sub_category', val ? { description: val } : null);

    const bp = _stagingData.blueprints.find(b => b.id === bpId);
    if (bp) {
        bp.sub_category = val ? { description: val } : null;
    }
}

function _startEdit(e) {
    const span = e.currentTarget;
    const entity = span.dataset.entity;
    const id = span.dataset.id;
    const field = span.dataset.field;

    let currentVal = span.textContent;
    let originalTag = span.dataset.originalTag || '';

    if (field === 'tags' && !originalTag) {
        currentVal = ''; // adding a new tag
    }

    const isMultiLine = field === 'extended_description';
    const input = document.createElement(isMultiLine ? 'textarea' : 'input');
    input.className = 'editable-input';
    input.value = currentVal;
    input.dataset.entity = entity;
    input.dataset.id = id;
    input.dataset.field = field;
    input.dataset.originalVal = originalTag || currentVal;
    input.dataset.isAddTag = field === 'tags' && !originalTag;
    input.dataset.isEditTag = field === 'tags' && !!originalTag;

    // Maintain dimensions during edit
    const isTableCell = span.parentElement.tagName === 'TD';
    if (!isTableCell) {
        input.style.width = Math.max(span.offsetWidth, 80) + 'px';
        if (isMultiLine) {
            input.style.height = Math.max(span.offsetHeight, 60) + 'px';
            input.style.resize = 'vertical';
        } else {
            input.style.height = Math.max(span.offsetHeight, 24) + 'px';
        }
    }

    span.replaceWith(input);
    input.focus();
    if (input.dataset.isAddTag !== 'true') input.select();

    input.addEventListener('blur', () => _commitEdit(input));
    input.addEventListener('keydown', (ev) => {
        if (ev.key === 'Enter') { ev.preventDefault(); input.blur(); }
        if (ev.key === 'Escape') { ev.preventDefault(); _cancelEdit(input); }
    });
}

function _commitEdit(input) {
    const entity = input.dataset.entity;
    const id = input.dataset.id;
    const field = input.dataset.field;
    const newRaw = input.value.trim();
    const origVal = input.dataset.originalVal;
    const isAddTag = input.dataset.isAddTag === 'true';
    const isEditTag = input.dataset.isEditTag === 'true';

    if (!isAddTag && newRaw === origVal) {
        _render();
        return;
    }
    if (isAddTag && newRaw === '') {
        _render();
        return;
    }

    let value = _normalizeValue(field, newRaw);

    if (field === 'tags') {
        const bp = _stagingData.blueprints.find(b => b.id === id);
        if (bp) {
            if (isAddTag) {
                if (value.length > 0) {
                    bp.tags = [...(bp.tags || []), ...value];
                }
            } else if (isEditTag) {
                if (value.length === 0 || value[0] === '') {
                    bp.tags = bp.tags.filter(t => t !== origVal);
                } else {
                    const idx = bp.tags.indexOf(origVal);
                    if (idx > -1) {
                        bp.tags.splice(idx, 1, ...value);
                    } else {
                        bp.tags = [...(bp.tags || []), ...value];
                    }
                }
            }
            value = bp.tags;
        }
    }

    _enqueueUpdate(entity, id, field, value);

    if (field !== 'tags') {
        if (entity === 'blueprint') {
            const bp = _stagingData.blueprints.find(b => b.id === id);
            if (bp) bp[field] = value;
        } else if (entity === 'item') {
            const it = _stagingData.items.find(i => i.item_id === id);
            if (it) it[field] = value;
        }
    }

    _render();
}

function _cancelEdit(input) {
    _render();
}

function _updatePhotoProposal(itemId, newProposal) {
    if (!Array.isArray(_stagingData.photo_proposals)) {
        _stagingData.photo_proposals = [];
    }
    const idx = _stagingData.photo_proposals.findIndex(p => p.item_id === itemId);
    if (idx !== -1) {
        _stagingData.photo_proposals[idx] = newProposal;
    } else {
        _stagingData.photo_proposals.push(newProposal);
    }
}

async function _handleUploadPhoto(e) {
    const btn = e.currentTarget;
    const itemId = btn.dataset.itemId;
    const jobId = btn.dataset.jobId || _jobId;
    if (!itemId || !jobId) return;

    requestPhotoUpload({
        onSuccess: async (compressedBlob) => {
            addMessage('Caricamento foto in corso...', 'info');
            btn.disabled = true;
            try {
                const result = await api.uploadStagingPhoto(jobId, itemId, compressedBlob);
                if (result?.data) {
                    if (result.data.photo_id) {
                        api.invalidatePhotoCache(result.data.photo_id);
                    } else if (result.data.photo_url) {
                        api.invalidatePhotoCache(result.data.photo_url);
                    }
                    _updatePhotoProposal(itemId, result.data);
                    _render();
                    addMessage('✅ Foto caricata con successo!', 'success');
                    const photoImg = document.getElementById('mob-staging-photo');
                    const photoPlaceholder = document.getElementById('mob-staging-photo-placeholder');
                    if (photoImg && photoPlaceholder && result.data.photo_url) {
                        photoImg.src = result.data.photo_url;
                        photoImg.style.display = 'block';
                        photoPlaceholder.style.display = 'none';
                    }
                }
            } catch (err) {
                addMessage(`❌ Upload foto fallito: ${err.message}`, 'error');
            } finally {
                btn.disabled = false;
            }
        },
        onError: (err) => {
            addMessage(`❌ Errore selezione foto: ${err.message || err}`, 'error');
        }
    });
}

let _activePhotoModalParams = null;

function _initPhotoUrlModalListeners() {
    const modal = document.getElementById('modal-staging-photo-url');
    if (!modal || modal._isBound) return;
    modal._isBound = true;

    const btnConfirm = document.getElementById('btn-confirm-staging-photo-url');
    const btnCancel = document.getElementById('btn-cancel-staging-photo-url');
    const btnClose = document.getElementById('btn-close-staging-photo-url');
    const input = document.getElementById('staging-modal-photo-url-input');

    btnConfirm?.addEventListener('click', _handleConfirmPhotoUrlModal);
    btnCancel?.addEventListener('click', closePhotoUrlModal);
    btnClose?.addEventListener('click', closePhotoUrlModal);

    modal.addEventListener('click', (e) => {
        if (e.target === modal) closePhotoUrlModal();
    });

    input?.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            e.preventDefault();
            _handleConfirmPhotoUrlModal();
        } else if (e.key === 'Escape') {
            e.preventDefault();
            closePhotoUrlModal();
        }
    });
}

export function openPhotoUrlModal(itemId, jobId, isMobile = false) {
    _initPhotoUrlModalListeners();
    _activePhotoModalParams = { itemId, jobId, isMobile };
    const modal = document.getElementById('modal-staging-photo-url');
    if (!modal) {
        const url = prompt('Inserisci URL immagine da Google:');
        if (url) {
            _submitPhotoUrlDirect(itemId, jobId, url, isMobile);
        }
        return;
    }

    const input = document.getElementById('staging-modal-photo-url-input');
    const errEl = document.getElementById('staging-modal-photo-url-error');
    const btnConfirm = document.getElementById('btn-confirm-staging-photo-url');

    if (input) input.value = '';
    if (errEl) {
        errEl.textContent = '';
        errEl.style.display = 'none';
    }
    if (btnConfirm) {
        btnConfirm.disabled = false;
        btnConfirm.textContent = 'Applica Foto';
    }

    modal.classList.add('active');
    setTimeout(() => input?.focus(), 100);
}

export function closePhotoUrlModal() {
    const modal = document.getElementById('modal-staging-photo-url');
    if (modal) modal.classList.remove('active');
    _activePhotoModalParams = null;
}

async function _handleConfirmPhotoUrlModal() {
    if (!_activePhotoModalParams) return;
    const { itemId, jobId, isMobile } = _activePhotoModalParams;
    const input = document.getElementById('staging-modal-photo-url-input');
    const errEl = document.getElementById('staging-modal-photo-url-error');
    const btnConfirm = document.getElementById('btn-confirm-staging-photo-url');

    const url = input ? input.value.trim() : '';
    if (!url) {
        if (errEl) {
            errEl.textContent = 'Inserisci un URL valido prima di applicare.';
            errEl.style.display = 'block';
        }
        input?.focus();
        return;
    }

    if (btnConfirm) {
        btnConfirm.disabled = true;
        btnConfirm.textContent = 'Salvataggio...';
    }
    if (errEl) errEl.style.display = 'none';

    try {
        const result = await api.retryPhoto(jobId, itemId, null, url);
        if (result?.data) {
            if (result.data.photo_id) {
                api.invalidatePhotoCache(result.data.photo_id);
            } else if (result.data.photo_url) {
                api.invalidatePhotoCache(result.data.photo_url);
            }
            _updatePhotoProposal(itemId, result.data);

            if (isMobile) {
                const photoImg = document.getElementById('mob-staging-photo');
                const photoPlaceholder = document.getElementById('mob-staging-photo-placeholder');
                const newUrl = result.data.url || result.data.photo_url;
                if (photoImg && photoPlaceholder && newUrl) {
                    photoImg.src = newUrl;
                    photoImg.style.display = 'block';
                    photoPlaceholder.style.display = 'none';
                }
            } else {
                _render();
            }

            closePhotoUrlModal();
            addMessage('✅ Foto aggiornata con successo!', 'success');
        }
    } catch (err) {
        if (errEl) {
            errEl.textContent = `Errore: ${err.message || "Impossibile scaricare l'immagine"}`;
            errEl.style.display = 'block';
        }
        if (btnConfirm) {
            btnConfirm.disabled = false;
            btnConfirm.textContent = 'Applica Foto';
        }
    }
}

function _handleSearchPhoto(e) {
    const btn = e.currentTarget;
    const query = btn.dataset.searchQuery;
    const itemId = btn.dataset.itemId;
    const jobId = btn.dataset.jobId || _jobId;
    if (!query) {
        addMessage('⚠️ Nessuna query di ricerca disponibile.', 'warn');
        return;
    }
    const searchUrl = `https://www.google.com/search?tbm=isch&q=${encodeURIComponent(query)}`;
    window.open(searchUrl, '_blank', 'noopener,noreferrer');

    if (itemId) {
        openPhotoUrlModal(itemId, jobId, false);
    }
}

function _handleSearchPhotoMobile(e) {
    const btn = e.currentTarget;
    const query = btn.dataset.searchQuery;
    const itemId = btn.dataset.itemId || _currentMobileItem?.item_id;
    const jobId = btn.dataset.jobId || _jobId;
    if (!query) {
        addMessage('⚠️ Nessuna query di ricerca disponibile.', 'warn');
        return;
    }
    const searchUrl = `https://www.google.com/search?tbm=isch&q=${encodeURIComponent(query)}`;
    window.open(searchUrl, '_blank', 'noopener,noreferrer');

    if (itemId) {
        openPhotoUrlModal(itemId, jobId, true);
    }
}

// ---- Operations queue ----

function _normalizeValue(field, rawStr) {
    if (LIST_FIELDS.has(field)) {
        return rawStr.split(',').map(s => s.trim().toLowerCase()).filter(Boolean);
    }
    if (field === 'quantity') return parseInt(rawStr, 10) || 1;
    return rawStr;
}

function _enqueueUpdate(entity, id, field, value) {
    if (entity === 'item') {
        const existingIdx = _operationsQueue.findIndex(
            op => op.op === 'update_item' && op.item_id === id
        );
        if (existingIdx !== -1) {
            _operationsQueue[existingIdx].fields = {
                ..._operationsQueue[existingIdx].fields,
                [field]: value,
            };
        } else {
            _operationsQueue.push({ op: 'update_item', item_id: id, fields: { [field]: value } });
        }
    } else if (entity === 'blueprint') {
        const existingIdx = _operationsQueue.findIndex(
            op => op.op === 'update_blueprint' && op.blueprint_id === id
        );
        if (existingIdx !== -1) {
            _operationsQueue[existingIdx].fields = {
                ..._operationsQueue[existingIdx].fields,
                [field]: value,
            };
        } else {
            _operationsQueue.push({ op: 'update_blueprint', blueprint_id: id, fields: { [field]: value } });
        }
    }
}

function _enqueueDelete(itemId) {
    _operationsQueue = _operationsQueue.filter(
        op => !(op.op === 'update_item' && op.item_id === itemId)
    );
    _operationsQueue.push({ op: 'delete_item', item_id: itemId });
}

async function _handleRefresh() {
    try {
        const result = await api.pollJobStatus(_jobId);
        if (result && result.data) {
            _stagingData = result.data;
            _operationsQueue = [];
            await _ensureCategoryHierarchy(_stagingData);
            _render();
            addMessage('🔄 Dati aggiornati dal server.', 'system');
        }
    } catch (err) {
        addMessage(`❌ Errore durante il refresh: ${err.message}`, 'error');
    }
}

async function _handleConfirm() {
    if (_isSingleItemJob() && _getBrandHasEan()) {
        let hasMissingEan = false;
        for (const it of (_stagingData?.items || [])) {
            const qty = Math.max(0, parseInt(it.quantity ?? 1, 10) || 0);
            if (qty <= 0) continue;
            const bcs = _getItemBarcodesArray(it);
            if (bcs.length < qty || bcs.slice(0, qty).some(b => !b || !String(b).trim())) {
                hasMissingEan = true;
                break;
            }
        }
        if (hasMissingEan) {
            document.querySelectorAll('.staging-piece-barcode-input').forEach(inp => {
                if (!(inp.value || '').trim()) {
                    inp.style.borderColor = 'var(--error)';
                }
            });
            addMessage('⚠️ Inserisci il codice Barcode / EAN per tutti i pezzi prima di confermare.', 'error');
            return;
        }
    }

    const btn = document.querySelector('.btn-confirm-import') || document.querySelector('.btn-apply-changes');
    if (btn) btn.disabled = true;
    try {
        if (_operationsQueue.length > 0) {
            const revRes = await api.submitRevisions(_jobId, _operationsQueue);
            _operationsQueue = [];
            if (revRes?.data) _stagingData = revRes.data;
        }
        await api.confirmIngestion(_jobId);
        addMessage('✅ Dati importati con successo nel catalogo.', 'success');
        document.dispatchEvent(new CustomEvent('ingestionDone', { detail: { jobId: _jobId } }));
    } catch (err) {
        addMessage(`❌ Conferma fallita: ${err.message}`, 'error');
        if (btn) btn.disabled = false;
    }
}

function _formatReasoning(text, codeX, codeY) {
    if (!text) return '';
    let cleaned = text;

    function replaceFor(t, code, letter, num) {
        if (!code) return t;
        // 1. Riferimenti con Articolo X/Y o Articolo 1/2
        t = t.replace(new RegExp(`\\b(dell|dall|nell|all|sull)['’]Articolo\\s+[${letter}${num}]\\b`, 'gi'), `$1'articolo ${code}`);
        t = t.replace(new RegExp(`\\bl['’]Articolo\\s+[${letter}${num}]\\b`, 'gi'), `l'articolo ${code}`);
        t = t.replace(new RegExp(`\\bdi\\s+Articolo\\s+[${letter}${num}]\\b`, 'gi'), `dell'articolo ${code}`);
        t = t.replace(new RegExp(`\\bda\\s+Articolo\\s+[${letter}${num}]\\b`, 'gi'), `dall'articolo ${code}`);
        t = t.replace(new RegExp(`\\bin\\s+Articolo\\s+[${letter}${num}]\\b`, 'gi'), `nell'articolo ${code}`);
        t = t.replace(new RegExp(`\\b(?:a|ad)\\s+Articolo\\s+[${letter}${num}]\\b`, 'gi'), `all'articolo ${code}`);
        t = t.replace(new RegExp(`\\bsu\\s+Articolo\\s+[${letter}${num}]\\b`, 'gi'), `sull'articolo ${code}`);
        t = t.replace(new RegExp(`\\bper\\s+Articolo\\s+[${letter}${num}]\\b`, 'gi'), `per l'articolo ${code}`);
        t = t.replace(new RegExp(`\\bArticolo\\s+[${letter}${num}]\\b`, 'gi'), `l'articolo ${code}`);

        // 2. Preposizioni seguite da lettera isolata (X o Y)
        t = t.replace(new RegExp(`\\bdi\\s+${letter}\\b`, 'g'), `dell'articolo ${code}`);
        t = t.replace(new RegExp(`\\bda\\s+${letter}\\b`, 'g'), `dall'articolo ${code}`);
        t = t.replace(new RegExp(`\\bin\\s+${letter}\\b`, 'g'), `nell'articolo ${code}`);
        t = t.replace(new RegExp(`\\b(?:a|ad)\\s+${letter}\\b`, 'g'), `all'articolo ${code}`);
        t = t.replace(new RegExp(`\\bsu\\s+${letter}\\b`, 'g'), `sull'articolo ${code}`);
        t = t.replace(new RegExp(`\\bper\\s+${letter}\\b`, 'g'), `per l'articolo ${code}`);
        t = t.replace(new RegExp(`\\btra\\s+${letter}\\b`, 'g'), `tra l'articolo ${code}`);
        t = t.replace(new RegExp(`\\bfra\\s+${letter}\\b`, 'g'), `fra l'articolo ${code}`);
        t = t.replace(new RegExp(`\\bcon\\s+${letter}\\b`, 'g'), `con l'articolo ${code}`);
        t = t.replace(new RegExp(`\\bl['’]${letter}\\b`, 'g'), `l'articolo ${code}`);

        // 3. Lettera isolata residua
        t = t.replace(new RegExp(`\\b${letter}\\b`, 'g'), `l'articolo ${code}`);
        return t;
    }

    cleaned = replaceFor(cleaned, codeX, 'X', '1');
    cleaned = replaceFor(cleaned, codeY, 'Y', '2');

    cleaned = cleaned.replace(/(^|[.!?]\s+)l['’]articolo\b/g, "$1L'articolo");
    cleaned = cleaned.replace(/(^|[.!?]\s+)dell['’]articolo\b/g, "$1Dell'articolo");
    return cleaned;
}

function _buildHeuristicReconciliationsSection(reconciliations, photoProposals) {
    const actionable = (reconciliations || []).filter(
        r => r && r.requires_confirmation && r.status === 'PENDING_USER_CONFIRMATION'
    );
    if (actionable.length === 0) return '';

    let html = `<div class="hitl-reconciliations-container">`;
    for (const rec of actionable) {
        const recId = _esc(rec.reconciliation_id || '');
        const dbBp = (rec.matched_db_blueprints || []).find(b => b.id === rec.merge_target_blueprint_id)
            || (rec.matched_db_blueprints || [])[0]
            || {};
        const incoming = (rec.incoming_items || [])[0] || {};

        // Colonna A (Blueprint già salvato nel magazzino) - visualizza il vendor code raw non mascherato
        const dbName = dbBp.article_name || 'Articolo a magazzino';
        const dbCode = dbBp.raw_vendor_code
            || (dbBp.variants && dbBp.variants.find(v => v.supplier_code)?.supplier_code)
            || (dbBp.variants && dbBp.variants[0]?.supplier_code)
            || dbBp.normalized_vendor_code
            || '';
        const dbPhotoUrl = dbBp.photo_url || (dbBp.variants && dbBp.variants.find(v => v.photo_url)?.photo_url) || null;
        const dbPhotoBodyHtml = dbPhotoUrl
            ? `<div class="hitl-card-body hitl-card-body--has-photo" onclick="if(window._openImageModal) window._openImageModal('${_esc(dbPhotoUrl)}')">
                   <img src="${_esc(dbPhotoUrl)}" alt="${_esc(dbName)}" class="hitl-card-img">
               </div>`
            : `<div class="hitl-card-body hitl-card-body--placeholder">
                   <div class="hitl-photo-placeholder"><span class="material-symbols-rounded hitl-photo-placeholder__icon">image</span><span class="hitl-photo-placeholder__text">Nessuna foto a catalogo</span></div>
               </div>`;

        // Colonna B (Articolo in ingresso)
        const stagingBp = (_stagingData?.blueprints || []).find(b => (rec.staging_blueprint_ids || []).includes(b.id));
        const incomingName = incoming.article_name || stagingBp?.article_name || 'Articolo in ingresso';
        const incomingCode = incoming.vendor_code || '';
        const incomingProposal = _findProposal(photoProposals, incoming.item_id);
        const incomingPhotoUrl = incoming.photo_url || incomingProposal?.url || incomingProposal?.photo_url || null;
        const incomingPhotoBodyHtml = incomingPhotoUrl
            ? `<div class="hitl-card-body hitl-card-body--has-photo" onclick="if(window._openImageModal) window._openImageModal('${_esc(incomingPhotoUrl)}')">
                   <img src="${_esc(incomingPhotoUrl)}" alt="${_esc(incomingName)}" class="hitl-card-img">
               </div>`
            : `<div class="hitl-card-body hitl-card-body--placeholder">
                   <div class="hitl-photo-placeholder"><span class="material-symbols-rounded hitl-photo-placeholder__icon">image</span><span class="hitl-photo-placeholder__text">Nessuna foto disponibile</span></div>
               </div>`;

        const isRetroactiveSplit = rec.kind === 'RETROACTIVE_SPLIT';
        const isRetroactiveMerge = rec.kind === 'RETROACTIVE_MERGE';
        const isColorAgnosticSafeguard = rec.kind === 'COLOR_AGNOSTIC_SAFEGUARD';
        const isOracleDisambiguation = rec.kind === 'DISAMBIGUATION' || (!isColorAgnosticSafeguard && !!rec.oracle);

        let headerTitle = "Rilevata una possibile coincidenza nel database";
        let subheaderText = isOracleDisambiguation
            ? "L'articolo in ingresso è molto simile ad un altro articolo presente nel database, sebbene i due codici siano diversi tra di loro. Confermi che si tratta di due articoli diversi, oppure sono due varianti cromatiche delle stesso articolo?"
            : "L’articolo in ingresso sembra essere una variante cromatica diversa di un articolo già presente nel database. Confermi il match, oppure si tratta di due articoli diversi?";
        let colABadge = "Presente nel database";
        let colBBadge = "Articolo in ingresso";
        let rejectBtnLabel = "No, sono articoli diversi";
        let confirmBtnLabel = "Si, sono lo stesso articolo";

        if (isColorAgnosticSafeguard) {
            headerTitle = "Rilevati due colori diversi con lo stesso codice articolo";
            subheaderText = "Esistono già articoli in magazzino con questo stesso codice fornitore ma con un colore differente. Si tratta effettivamente di due varianti cromatiche distinte (codifica Color-Agnostic) oppure di un errore di importazione sul colore?";
            colABadge = "Presente in magazzino";
            colBBadge = "Articolo in ingresso";
            rejectBtnLabel = "No, è un errore di importazione sul colore";
            confirmBtnLabel = "Sì, sono due varianti cromatiche distinte";
        } else if (isRetroactiveSplit) {
            headerTitle = "Rilevata divisione retroattiva nel database";
            subheaderText = "Alla luce della nuova regola sul codice articolo, un articolo già presente nel database raggruppa due codici modello differenti. Confermi la separazione in due articoli distinti, oppure vuoi mantenerli uniti?";
            colABadge = "Articolo a magazzino #1";
            colBBadge = "Articolo a magazzino #2 (da separare)";
            rejectBtnLabel = "No, mantieni come adesso";
            confirmBtnLabel = "Si, separa in due articoli";
        } else if (isRetroactiveMerge) {
            headerTitle = "Rilevata possibile coincidenza retroattiva nel database";
            subheaderText = "Alla luce della nuova regola sul codice articolo, questi due articoli già presenti nel database risultano essere varianti cromatiche dello stesso modello. Confermi l'unione, oppure si tratta di due articoli diversi?";
            colABadge = "Presente nel database";
            colBBadge = "Presente nel database";
            rejectBtnLabel = "No, sono articoli diversi";
            confirmBtnLabel = "Si, sono lo stesso articolo";
        }

        const existingColorsText = (rec.existing_colors || []).join(', ');
        const incomingColorsText = (rec.incoming_colors || incoming.colors || []).join(', ');
        const dbColorRowHtml = isColorAgnosticSafeguard && existingColorsText
            ? `<div class="hitl-card-subheader" style="margin-top:2px;"><span class="hitl-card-label">Colore a magazzino:</span> <span class="hitl-card-code">${_esc(existingColorsText)}</span></div>`
            : '';
        const incomingColorRowHtml = isColorAgnosticSafeguard && incomingColorsText
            ? `<div class="hitl-card-subheader" style="margin-top:2px;"><span class="hitl-card-label">Colore in ingresso:</span> <span class="hitl-card-code">${_esc(incomingColorsText)}</span></div>`
            : '';

        // Tabella Analisi AI sui due articoli (quando l'oracolo ha valutato le dimensioni)
        let oracleTableHtml = '';
        if (rec.oracle && rec.oracle.dimensions) {
            const dimMap = {
                TYPOLOGY: "Tipologia articolo",
                LINE: "Linea",
                SIZE: "Dimensioni",
                MATERIAL: "Materiali",
                CONSTRUCTION: "Dettagli costruttivi"
            };
            const rows = Object.entries(rec.oracle.dimensions).map(([dimKey, dimData]) => {
                const label = dimMap[dimKey] || dimKey;
                let iconHtml = '';
                if (dimData.verdict === 'MATCH') {
                    iconHtml = '<span class="material-symbols-rounded hitl-ai-icon hitl-ai-icon--match" title="Compatibile">check_circle</span>';
                } else if (dimData.verdict === 'CONFLICT') {
                    iconHtml = '<span class="material-symbols-rounded hitl-ai-icon hitl-ai-icon--conflict" title="Conflitto">cancel</span>';
                } else {
                    iconHtml = '<span class="hitl-ai-icon hitl-ai-icon--unknown" title="Non specificato">—</span>';
                }
                const cleanedReasoning = _formatReasoning(dimData.reasoning || '', incomingCode, dbCode);
                return `
                    <tr>
                        <td class="hitl-ai-analysis__col-dim">${_esc(label)}</td>
                        <td class="hitl-ai-analysis__col-verdict">${iconHtml}</td>
                        <td class="hitl-ai-analysis__col-reasoning">${_esc(cleanedReasoning)}</td>
                    </tr>
                `;
            }).join('');

            oracleTableHtml = `
                <div class="hitl-ai-analysis">
                    <div class="hitl-ai-analysis__header">
                        <span class="material-symbols-rounded" style="font-size:18px;color:var(--accent);">psychology</span>
                        <span>Risultati analisi AI sui due articoli</span>
                    </div>
                    <table class="hitl-ai-analysis__table">
                        <tbody>${rows}</tbody>
                    </table>
                </div>
            `;
        }

        html += `
            <div class="hitl-reconciliation-box" data-rec-id="${recId}">
                <div class="hitl-box-header">
                    <div class="hitl-box-header__left">
                        <span class="material-symbols-rounded hitl-box-header__icon">warning</span>
                        <h3 class="hitl-box-header__title">${_esc(headerTitle)}</h3>
                    </div>
                    <span class="hitl-status-chip">In attesa di conferma</span>
                </div>
                <p class="hitl-box-subheader">
                    ${subheaderText}
                </p>
                <div class="hitl-columns-grid">
                    <!-- Colonna A (Sinistra: Blueprint a magazzino) -->
                    <div class="hitl-card hitl-card--db">
                        <div class="hitl-card-header">
                            <span class="hitl-card-badge">${_esc(colABadge)}</span>
                            <div class="hitl-card-title">${_esc(dbName)}</div>
                        </div>
                        <div class="hitl-card-subheader">
                            <span class="hitl-card-label">Codice modello:</span>
                            <span class="hitl-card-code">${_esc(dbCode || '-')}</span>
                        </div>
                        ${dbColorRowHtml}
                        ${dbPhotoBodyHtml}
                    </div>

                    <!-- Colonna B (Destra: Articolo in entrata o secondo elemento) -->
                    <div class="hitl-card hitl-card--incoming">
                        <div class="hitl-card-header">
                            <span class="hitl-card-badge hitl-card-badge--incoming">${_esc(colBBadge)}</span>
                            <div class="hitl-card-title">${_esc(incomingName)}</div>
                        </div>
                        <div class="hitl-card-subheader">
                            <span class="hitl-card-label">Codice modello:</span>
                            <span class="hitl-card-code">${_esc(incomingCode || '-')}</span>
                        </div>
                        ${incomingColorRowHtml}
                        ${incomingPhotoBodyHtml}
                    </div>
                </div>
                ${oracleTableHtml}
                <div class="hitl-box-footer">
                    <button type="button" class="btn-hitl-reject${isColorAgnosticSafeguard ? ' btn-hitl-neutral' : ''}" data-rec-id="${recId}">
                        ${_esc(rejectBtnLabel)}
                    </button>
                    <button type="button" class="btn-hitl-confirm${isColorAgnosticSafeguard ? ' btn-hitl-neutral' : ''}" data-rec-id="${recId}">
                        ${_esc(confirmBtnLabel)}
                    </button>
                </div>
            </div>
        `;
    }
    html += `</div>`;
    return html;
}

async function _handleHeuristicDecision(reconciliationId, opName) {
    if (!reconciliationId) return;
    try {
        const rec = (_stagingData?.heuristic_reconciliations || []).find(
            r => r.reconciliation_id === reconciliationId
        );
        const opPayload = { op: opName, reconciliation_id: reconciliationId };
        if (opName === 'reject_heuristic_reconciliation' && rec?.kind === 'COLOR_AGNOSTIC_SAFEGUARD') {
            const existingCols = (rec.existing_colors || []).join(', ');
            const incomingCols = (rec.incoming_colors || rec.incoming_items?.[0]?.colors || []).join(', ');
            const chosenColor = window.prompt(
                `Inserisci il colore corretto da assegnare a questo articolo e retroattivamente a tutti gli articoli in magazzino con colore "${existingCols}":\n` +
                `(Colore in magazzino: "${existingCols}" — Colore in ingresso: "${incomingCols}")`,
                incomingCols || existingCols
            );
            if (chosenColor === null || !chosenColor.trim()) {
                return;
            }
            opPayload.fields = { corrected_color: chosenColor.trim() };
        }
        const ops = [..._operationsQueue, opPayload];
        const result = await api.submitRevisions(_jobId, ops);
        _operationsQueue = [];
        if (result?.data) _stagingData = result.data;
        _render();
    } catch (err) {
        addMessage(`❌ Operazione fallita: ${err.message}`, 'error');
    }
}

