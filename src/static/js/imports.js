import * as api from './api.js';
import * as staging from './staging.js';
import { addMessage, enterSplitScreen, exitSplitScreen, _esc } from './main.js';
import { setupBarcodeScanner } from './barcode_scanner.js';

let _activeJobId = null;
let _pollingInterval = null;
let _activeSingleScanInput = null;

function _getSelectedBrandHasEan(brandId) {
    if (!brandId) return true;
    const brand = (window.__LTDB_BRANDS__ || []).find(b => String(b.id) === String(brandId));
    return brand ? brand.has_ean !== false : true;
}

function _readSingleBarcodeRows() {
    const tbody = document.getElementById('single-barcodes-tbody');
    if (!tbody) return [];
    return Array.from(tbody.querySelectorAll('.single-piece-barcode')).map(inp => inp.value || '');
}

function _renderSingleBarcodeRows(values) {
    const tbody = document.getElementById('single-barcodes-tbody');
    const countBadge = document.getElementById('single-barcode-count-badge');
    const applyAllBtn = document.getElementById('btn-single-apply-all-barcodes');
    if (!tbody) return;

    const rows = values.length > 0 ? values : [''];
    if (countBadge) {
        countBadge.textContent = rows.length === 1 ? '1 pezzo' : `${rows.length} pezzi`;
    }
    if (applyAllBtn) {
        applyAllBtn.style.display = rows.length > 1 ? 'inline-flex' : 'none';
    }

    tbody.innerHTML = rows.map((val, idx) => `
        <tr class="edit-barcode-row" data-piece-index="${idx}">
            <td style="width: 84px;">
                <span class="edit-barcode-piece-label">Pezzo #${idx + 1}</span>
            </td>
            <td>
                <input
                    ${idx === 0 ? 'id="single-barcode"' : ''}
                    type="text"
                    class="form-control edit-piece-barcode single-piece-barcode"
                    data-piece-index="${idx}"
                    value="${_esc(val)}"
                    placeholder="Inserisci il barcode o EAN"
                >
            </td>
            <td class="btn-scan-field--mobile-only" style="width: 44px; text-align: center;">
                <button
                    ${idx === 0 ? 'id="btn-scan-single-barcode"' : ''}
                    type="button"
                    class="btn-scan-field btn-scan-single-piece"
                    data-piece-index="${idx}"
                    title="Scansiona barcode con la fotocamera"
                    style="padding: 4px 8px;"
                >
                    <span class="material-symbols-rounded" style="font-size: 16px;">photo_camera</span>
                </button>
            </td>
        </tr>
    `).join('');

    tbody.querySelectorAll('.single-piece-barcode').forEach(inp => {
        inp.addEventListener('input', () => {
            inp.style.borderColor = '';
        });
    });

    tbody.querySelectorAll('.btn-scan-single-piece').forEach(btn => {
        btn.addEventListener('click', (e) => {
            e.preventDefault();
            const row = btn.closest('.edit-barcode-row');
            _activeSingleScanInput = row ? row.querySelector('.single-piece-barcode') : null;
            const camInput = document.getElementById('single-barcode-camera-input');
            if (camInput) {
                camInput.value = '';
                camInput.click();
            }
        });
    });
}

function _syncSingleBarcodeTableToQty() {
    const qtyEl = document.getElementById('single-qty');
    const rawQty = parseInt(qtyEl?.value ?? '1', 10);
    const targetQty = Math.max(1, Math.min(500, isNaN(rawQty) ? 1 : rawQty));
    const current = _readSingleBarcodeRows();
    while (current.length < targetQty) {
        current.push(''); // Nessun prefill automatico
    }
    if (current.length > targetQty) {
        current.length = targetQty;
    }
    _renderSingleBarcodeRows(current);
}

function _updateSingleBarcodeRequiredLabel() {
    const brandId = document.getElementById('single-brand')?.value || '';
    const labelEl = document.getElementById('single-barcode-label');
    if (!labelEl) return;
    const hasEan = _getSelectedBrandHasEan(brandId);
    labelEl.textContent = hasEan ? 'Barcode / EAN Pezzi *' : 'Barcode / EAN Pezzi (opzionale)';
}

function _handleApplyAllSingleBarcodes() {
    const current = _readSingleBarcodeRows().map(v => v.replace(/\s+/g, ''));
    const sourceBc = current.find(v => v.length > 0) || '';
    if (!sourceBc) {
        addMessage('⚠️ Inserisci prima un barcode in almeno una riga per copiarlo su tutte le altre.', 'error');
        return;
    }
    _renderSingleBarcodeRows(current.map(() => sourceBc));
}

export function renderForms() {
    const ddtContainer = document.getElementById('ddt-form-container');
    const articleContainer = document.getElementById('article-form-container');
    if (!ddtContainer || !articleContainer) return;
    
    const brands = (window.__LTDB_BRANDS__ || [])
        .slice()
        .sort((a, b) => a.name.localeCompare(b.name, 'it', { sensitivity: 'base' }));
    const brandOptions = brands.map(b => `<option value="${_esc(b.id)}">${_esc(b.name)}</option>`).join('');

    ddtContainer.innerHTML = `
        <div class="import-form">
            <h2 style="margin-bottom:20px;">Importa DDT</h2>
            <div class="form-group">
                <label>Brand</label>
                <select id="ddt-brand" class="form-control">
                    <option value="">-- Seleziona brand --</option>
                    ${brandOptions}
                </select>
            </div>
            <div class="form-group">
                <label>Percorso file PDF (sul server)</label>
                <input id="ddt-filepath" class="form-control" type="text" placeholder="es. /data/ddt/documento.pdf">
            </div>
            <button id="btn-submit-ddt" class="btn-primary" style="width: 100%; margin-top: 20px;">Importa</button>
            <div id="ddt-status" style="margin-top: 15px; font-weight: 500;"></div>
        </div>
    `;
    
    articleContainer.innerHTML = `
        <div class="import-form">
            <h2 style="margin-bottom:20px;">Importa Articolo Singolo</h2>
            <div class="form-group">
                <label>Brand *</label>
                <select id="single-brand" class="form-control">
                    <option value="">-- Seleziona brand --</option>
                    ${brandOptions}
                </select>
            </div>
            <div class="form-group">
                <label>Codice Fornitore *</label>
                <input id="single-vendor" class="form-control" type="text" placeholder="Inserisci il codice del fornitore">
            </div>
            <div class="form-group">
                <label>Nome Articolo</label>
                <input id="single-name" class="form-control" type="text" placeholder="Inserisci il nome dell'articolo">
            </div>
            <div class="form-group">
                <label>Quantità *</label>
                <input id="single-qty" class="form-control" type="number" value="1" min="1">
            </div>
            <div class="form-group edit-barcodes-section">
                <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap;">
                    <label id="single-barcode-label" style="margin-bottom: 0;">Barcode / EAN Pezzi *</label>
                    <div style="display: flex; align-items: center; gap: 8px;">
                        <button
                            type="button"
                            id="btn-single-apply-all-barcodes"
                            class="btn-secondary"
                            style="display: none; padding: 3px 8px; font-size: 11px;"
                            title="Copia il primo barcode compilato in tutte le righe"
                        >
                            Applica a tutte le righe
                        </button>
                        <span id="single-barcode-count-badge" style="font-size: 11px; color: var(--text-muted); font-weight: 500;">1 pezzo</span>
                    </div>
                </div>
                <div class="edit-barcodes-table-wrap" style="margin-top: 6px;">
                    <table class="edit-barcodes-table">
                        <tbody id="single-barcodes-tbody"></tbody>
                    </table>
                </div>
            </div>
            <div class="form-group">
                <label>Colore *</label>
                <input id="single-colors" class="form-control" type="text" placeholder="Es: Rosso, Blu">
            </div>
            <button id="btn-submit-single" class="btn-primary" style="width: 100%; margin-top: 20px;">Importa</button>
            <div id="single-status" style="margin-top: 15px; font-weight: 500;"></div>
        </div>
    `;
    
    _renderSingleBarcodeRows(['']);
    _updateSingleBarcodeRequiredLabel();

    document.getElementById('btn-submit-ddt').addEventListener('click', submitDDTForm);
    document.getElementById('btn-submit-single').addEventListener('click', submitSingleItemForm);
    document.getElementById('single-brand')?.addEventListener('change', _updateSingleBarcodeRequiredLabel);
    document.getElementById('btn-single-apply-all-barcodes')?.addEventListener('click', _handleApplyAllSingleBarcodes);

    const qtyInput = document.getElementById('single-qty');
    if (qtyInput) {
        qtyInput.addEventListener('input', _syncSingleBarcodeTableToQty);
        qtyInput.addEventListener('change', () => {
            const parsed = parseInt(qtyInput.value, 10);
            if (isNaN(parsed) || parsed < 1) qtyInput.value = '1';
            _syncSingleBarcodeTableToQty();
        });
    }

    setupBarcodeScanner({
        cameraInputId: 'single-barcode-camera-input',
        triggerBtnIds: [],
        onSuccess: (barcode) => {
            const targetInput = _activeSingleScanInput || document.getElementById('single-barcode');
            if (targetInput) {
                targetInput.value = barcode;
                targetInput.style.borderColor = '';
                targetInput.dispatchEvent(new Event('input', { bubbles: true }));
            }
            _activeSingleScanInput = null;
        },
        onError: () => {
            _activeSingleScanInput = null;
        },
        showToastFn: (msg, type) => {
            addMessage(msg, type === 'error' ? 'error' : 'system');
        }
    });
}

function _val(id) { return document.getElementById(id)?.value?.trim() ?? ''; }

async function submitDDTForm() {
    const brandId = _val('ddt-brand');
    const filePath = _val('ddt-filepath');
    const statusEl = document.getElementById('ddt-status');
    const btn = document.getElementById('btn-submit-ddt');

    if (!brandId || !filePath) {
        addMessage('⚠️ Compila tutti i campi obbligatori.', 'error');
        return;
    }

    btn.disabled = true;
    statusEl.innerHTML = '<span class="spinner"></span> Avvio importazione...';
    try {
        const { job_id } = await api.extractDDT(filePath, brandId);
        startPolling(job_id, statusEl, btn);
    } catch (err) {
        statusEl.innerHTML = `<span style="color:var(--error);">❌ Errore: ${err.message}</span>`;
        addMessage(`Errore importazione DDT: ${err.message}`, 'error');
        btn.disabled = false;
    }
}

function _buildValidatedSingleItemPayload(typoWarningConfirmed = false) {
    const brandId = _val('single-brand');
    const rawVendor = _val('single-vendor');
    const vendorCode = rawVendor.trim().replace(/\s+/g, ' ').toUpperCase();
    const rawName = _val('single-name');
    const articleName = rawName.trim().replace(/\s+/g, ' ');
    const rawColors = _val('single-colors');
    const colors = rawColors ? rawColors.split(',').map(s => s.trim().replace(/\s+/g, '')).filter(Boolean) : [];
    const qty = Math.max(1, parseInt(_val('single-qty'), 10) || 1);

    const vendorInput = document.getElementById('single-vendor');
    if (vendorInput) vendorInput.value = vendorCode;

    // Ensure barcode rows match quantity
    _syncSingleBarcodeTableToQty();
    const barcodeInputs = Array.from(document.querySelectorAll('#single-barcodes-tbody .single-piece-barcode'));
    const cleanedBarcodes = barcodeInputs.map(inp => {
        const cleaned = (inp.value || '').replace(/\s+/g, '');
        inp.value = cleaned;
        inp.style.borderColor = '';
        return cleaned;
    });

    if (!brandId || !vendorCode) {
        addMessage('⚠️ Compila i campi obbligatori (Brand e Codice Fornitore).', 'error');
        return null;
    }

    const brandHasEan = _getSelectedBrandHasEan(brandId);
    if (brandHasEan) {
        let missingCount = 0;
        barcodeInputs.forEach((inp, idx) => {
            if (!cleanedBarcodes[idx]) {
                inp.style.borderColor = 'var(--error)';
                missingCount++;
            }
        });
        if (missingCount > 0) {
            addMessage(
                `⚠️ Inserisci il codice Barcode / EAN per tutti i ${qty} pezzi (obbligatorio per il brand selezionato).`,
                'error'
            );
            return null;
        }
    }

    const firstNonEmpty = cleanedBarcodes.find(Boolean) || null;
    const payload = {
        brand_id: brandId,
        vendor_code: vendorCode,
        article_name: articleName || null,
        barcode: firstNonEmpty,
        barcodes: cleanedBarcodes.map(b => b || null),
        quantity: qty,
        colors: colors,
    };
    if (typoWarningConfirmed) {
        payload.typo_warning_confirmed = true;
    }
    return payload;
}

async function submitSingleItemForm() {
    const statusEl = document.getElementById('single-status');
    const btn = document.getElementById('btn-submit-single');
    const payload = _buildValidatedSingleItemPayload(false);
    if (!payload) return;

    btn.disabled = true;
    statusEl.innerHTML = '<span class="spinner"></span> Avvio importazione...';
    try {
        const { job_id } = await api.ingestSingleItem(payload);
        startPolling(job_id, statusEl, btn);
    } catch (err) {
        statusEl.innerHTML = `<span style="color:var(--error);">❌ Errore: ${err.message}</span>`;
        addMessage(`Errore importazione: ${err.message}`, 'error');
        btn.disabled = false;
    }
}

function showTypoWarningModal(d, onEdit, onConfirm) {
    const modal = document.getElementById('modal-typo-warning');
    if (!modal) {
        const proceed = window.confirm(
            `⚠️ Possibile refuso nel codice fornitore:\n` +
            `Codice inserito: ${d.suspect_code || ''}\n` +
            `Modello simile esistente: ${d.suggested_match || ''} (${d.blueprint_name || ''})\n` +
            `${d.reason || ''}\n\n` +
            `Clicca 'Annulla' per correggere il codice, o 'OK' per procedere comunque.`
        );
        if (proceed) onConfirm();
        else onEdit();
        return;
    }

    const suspectEl = document.getElementById('typo-modal-suspect-code');
    const suggestedEl = document.getElementById('typo-modal-suggested-code');
    const bpNameEl = document.getElementById('typo-modal-blueprint-name');
    const reasonEl = document.getElementById('typo-modal-reason');

    if (suspectEl) suspectEl.textContent = d.suspect_code || '-';
    if (suggestedEl) suggestedEl.textContent = d.suggested_match || '-';
    if (bpNameEl) bpNameEl.textContent = d.blueprint_name ? `(${d.blueprint_name})` : '';
    if (reasonEl) reasonEl.textContent = d.reason || 'Distanza minima da un codice esistente';

    const btnEdit = document.getElementById('btn-typo-modal-edit');
    const btnConfirm = document.getElementById('btn-typo-modal-confirm');
    const btnClose = document.getElementById('btn-close-typo-warning');

    const cleanup = () => {
        modal.classList.remove('active');
        btnEdit?.removeEventListener('click', handleEdit);
        btnConfirm?.removeEventListener('click', handleConfirm);
        btnClose?.removeEventListener('click', handleEdit);
        modal.removeEventListener('click', handleBackdrop);
        document.removeEventListener('keydown', handleKey);
    };

    const handleEdit = () => {
        cleanup();
        onEdit();
    };

    const handleConfirm = () => {
        cleanup();
        onConfirm();
    };

    const handleBackdrop = (e) => {
        if (e.target === modal) {
            handleEdit();
        }
    };

    const handleKey = (e) => {
        if (e.key === 'Escape') {
            handleEdit();
        }
    };

    btnEdit?.addEventListener('click', handleEdit);
    btnConfirm?.addEventListener('click', handleConfirm);
    btnClose?.addEventListener('click', handleEdit);
    modal.addEventListener('click', handleBackdrop);
    document.addEventListener('keydown', handleKey);

    modal.classList.add('active');
}

function startPolling(jobId, statusEl, btn) {
    if (_pollingInterval) clearInterval(_pollingInterval);
    _activeJobId = jobId;
    
    _pollingInterval = setInterval(async () => {
        try {
            const statusData = await api.pollJobStatus(jobId);
            if (statusData.status === 'COMPLETED') {
                clearInterval(_pollingInterval);
                _pollingInterval = null;
                _activeJobId = null;
                
                statusEl.innerHTML = `<span style="color:var(--status-success);">Elaborazione completata.</span>`;
                btn.disabled = false;
                
                enterSplitScreen();
                staging.renderStagingPanel(statusData.data, jobId);
            } else if (statusData.status === 'TYPO_WARNING') {
                clearInterval(_pollingInterval);
                _pollingInterval = null;
                _activeJobId = null;
                btn.disabled = false;
                const d = statusData.data || {};

                showTypoWarningModal(
                    d,
                    () => {
                        const vendorInput = document.getElementById('single-vendor');
                        if (vendorInput) {
                            vendorInput.focus();
                            vendorInput.select();
                        }
                        statusEl.innerHTML = `<span style="color:var(--text-muted);">Verifica il codice fornitore e premi di nuovo Importa.</span>`;
                    },
                    async () => {
                        const payload = _buildValidatedSingleItemPayload(true);
                        if (!payload) return;
                        statusEl.innerHTML = `<span class="spinner"></span> Invio con conferma in corso...`;
                        btn.disabled = true;
                        try {
                            const { job_id } = await api.ingestSingleItem(payload);
                            startPolling(job_id, statusEl, btn);
                        } catch (e) {
                            statusEl.innerHTML = `<span style="color:var(--error);">❌ Errore: ${e.message}</span>`;
                            btn.disabled = false;
                        }
                    }
                );
            } else if (statusData.status === 'ERROR') {
                clearInterval(_pollingInterval);
                _pollingInterval = null;
                _activeJobId = null;
                const errMsg = statusData.data?.error || 'Errore sconosciuto';
                statusEl.innerHTML = `<span style="color:var(--error);">❌ Fallito: ${errMsg}</span>`;
                btn.disabled = false;
            } else {
                statusEl.innerHTML = `<span class="spinner"></span> Elaborazione in corso...`;
            }
        } catch (err) {
            console.error('Polling error:', err);
        }
    }, 2000);
}

document.addEventListener('ingestionDone', () => {
    exitSplitScreen();

    // Reset DDT form
    if (document.getElementById('ddt-brand')) document.getElementById('ddt-brand').value = '';
    if (document.getElementById('ddt-filepath')) document.getElementById('ddt-filepath').value = '';
    if (document.getElementById('ddt-status')) document.getElementById('ddt-status').innerHTML = '';

    // Reset Single Article form (preservando brand e colore fissi per importazioni multiple)
    if (document.getElementById('single-vendor')) document.getElementById('single-vendor').value = '';
    if (document.getElementById('single-name')) document.getElementById('single-name').value = '';
    if (document.getElementById('single-qty')) document.getElementById('single-qty').value = '1';
    _renderSingleBarcodeRows(['']);
    _updateSingleBarcodeRequiredLabel();
    if (document.getElementById('single-status')) document.getElementById('single-status').innerHTML = '';
});
