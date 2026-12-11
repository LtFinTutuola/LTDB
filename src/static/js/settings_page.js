/**
 * settings_page.js
 * Client-side logic for the Settings page in LTDB:
 * - Tab 1 (Admin only): System (Database) & Google Gemini AI configuration.
 * - Tab 2 (Admin & Cassa): Cash Register Excel file path, column mapping (article code,
 *   phone number, customer info), live Edge Forwarder diagnostics, and Force Sync.
 * - Tab 3 (Admin only): User Management (IAM) & session revocation.
 */
import * as api from './api.js';

function showToast(message, type = 'success') {
    const toast = document.createElement('div');
    toast.style.position = 'fixed';
    toast.style.bottom = '24px';
    toast.style.right = '24px';
    toast.style.padding = '12px 20px';
    toast.style.borderRadius = 'var(--radius-sm)';
    toast.style.background = type === 'error' ? 'var(--error)' : 'var(--bg-elevated)';
    toast.style.color = '#fff';
    toast.style.border = type === 'error' ? '1px solid var(--error)' : '1px solid var(--border-color)';
    toast.style.boxShadow = '0 8px 16px rgba(0,0,0,0.3)';
    toast.style.zIndex = '9999';
    toast.style.fontSize = '13px';
    toast.style.display = 'flex';
    toast.style.alignItems = 'center';
    toast.style.gap = '8px';
    toast.style.transition = 'opacity 0.25s ease';

    const icon = document.createElement('span');
    icon.className = 'material-symbols-rounded';
    icon.style.fontSize = '18px';
    icon.textContent = type === 'error' ? 'error' : 'check_circle';
    toast.appendChild(icon);

    const text = document.createElement('span');
    text.textContent = message;
    toast.appendChild(text);

    document.body.appendChild(toast);

    setTimeout(() => {
        toast.style.opacity = '0';
        setTimeout(() => toast.remove(), 250);
    }, 3500);
}

const currentUser = window.__LTDB_USER__ || { role: 'admin' };
const isAdmin = currentUser.role === 'admin';

// State
let initialSystemSettings = null;
let initialExcelSettings = null;
let initialLoyaltySettings = null;
let loyaltyTiersDraft = [];
let editingLoyaltyTierIdx = null;
let usersList = [];
let statusPollTimer = null;

// DOM references
const dom = {
    // Tabs & Sections
    tabBtnConfig: document.getElementById('tab-btn-config'),
    tabBtnExcel: document.getElementById('tab-btn-excel'),
    tabBtnLoyalty: document.getElementById('tab-btn-loyalty'),
    tabBtnUsers: document.getElementById('tab-btn-users'),
    settingsForm: document.getElementById('settings-form'),
    excelSection: document.getElementById('excel-settings-section'),
    loyaltySection: document.getElementById('loyalty-settings-section'),
    usersSection: document.getElementById('users-section'),
    loadingState: document.getElementById('loading-state'),

    // System & Gemini inputs (Admin only)
    inputDb: document.getElementById('setting-db'),
    inputGeminiToken: document.getElementById('setting-gemini-token'),
    btnToggleToken: document.getElementById('btn-toggle-token'),
    iconToggleToken: document.getElementById('icon-toggle-token'),
    inputGeminiModel: document.getElementById('setting-gemini-model'),
    btnSave: document.getElementById('btn-save-settings'),
    btnReset: document.getElementById('btn-reset-settings'),

    // Excel inputs (Admin & Cassa)
    excelForm: document.getElementById('excel-settings-form'),
    inputExcelPath: document.getElementById('setting-excel-path'),
    inputExcelCol: document.getElementById('setting-excel-col'),
    inputExcelPhoneCol: document.getElementById('setting-excel-phone-col'),
    inputExcelStatusCol: document.getElementById('setting-excel-status-col'),
    inputExcelStartRow: document.getElementById('setting-excel-start-row'),
    btnSaveExcel: document.getElementById('btn-save-excel-settings'),
    btnResetExcel: document.getElementById('btn-reset-excel-settings'),
    btnForceSync: document.getElementById('btn-force-sync'),
    btnRefreshAgentStatus: document.getElementById('btn-refresh-agent-status'),
    statusReadable: document.getElementById('agent-status-readable'),
    statusMonitored: document.getElementById('agent-status-monitored'),
    statusReported: document.getElementById('agent-status-reported'),
    statusPending: document.getElementById('agent-status-pending'),

    // Loyalty Settings (Admin only)
    loyaltyForm: document.getElementById('loyalty-settings-form'),
    inputLoyaltyEuroPerPoint: document.getElementById('loyalty-euro-per-point'),
    inputLoyaltyMaxButtons: document.getElementById('loyalty-max-buttons'),
    inputLoyaltyBdayMult: document.getElementById('loyalty-bday-mult'),
    inputLoyaltyBdayDays: document.getElementById('loyalty-bday-days'),
    inputLoyaltyWindowSec: document.getElementById('loyalty-window-sec'),
    inputLoyaltyPendingSec: document.getElementById('loyalty-pending-sec'),
    inputLoyaltyManualMin: document.getElementById('loyalty-manual-min'),
    loyaltyTiersTbody: document.getElementById('loyalty-tiers-tbody'),
    btnAddLoyaltyTier: document.getElementById('btn-add-loyalty-tier'),
    btnResetLoyalty: document.getElementById('btn-reset-loyalty-settings'),
    btnSaveLoyalty: document.getElementById('btn-save-loyalty-settings'),

    // Loyalty Tier Popup Modal (Admin only)
    modalLoyaltyTier: document.getElementById('modal-loyalty-tier'),
    modalLoyaltyTierTitle: document.getElementById('modal-loyalty-tier-title'),
    formLoyaltyTier: document.getElementById('form-loyalty-tier'),
    btnCloseLoyaltyTier: document.getElementById('btn-close-loyalty-tier'),
    btnCancelLoyaltyTier: document.getElementById('btn-cancel-loyalty-tier'),
    inputTierCode: document.getElementById('tier-modal-code'),
    inputTierPoints: document.getElementById('tier-modal-points'),
    inputTierType: document.getElementById('tier-modal-type'),
    inputTierValue: document.getElementById('tier-modal-value'),
    inputTierCap: document.getElementById('tier-modal-cap'),
    inputTierBtnLabel: document.getElementById('tier-modal-btn-label'),
    tierBtnCounter: document.getElementById('tier-modal-btn-counter'),
    inputTierDisplay: document.getElementById('tier-modal-display'),
    inputTierActive: document.getElementById('tier-modal-active'),
    inputTierStackable: document.getElementById('tier-modal-stackable'),

    // Users IAM (Admin only)
    createUserForm: document.getElementById('create-user-form'),
    newUsername: document.getElementById('new-user-username'),
    newPassword: document.getElementById('new-user-password'),
    newRole: document.getElementById('new-user-role'),
    usersTbody: document.getElementById('users-tbody'),
    btnRevokeAll: document.getElementById('btn-revoke-all'),
};

function setTabButtonStyle(btn, active) {
    if (!btn) return;
    btn.style.borderBottom = active ? '2px solid var(--accent)' : '2px solid transparent';
    btn.style.color = active ? 'var(--accent)' : 'var(--text-muted)';
    btn.style.fontWeight = active ? '600' : '500';
}

function stopStatusPolling() {
    if (statusPollTimer) {
        clearInterval(statusPollTimer);
        statusPollTimer = null;
    }
}

function startStatusPolling() {
    stopStatusPolling();
    loadAgentStatus();
    statusPollTimer = setInterval(loadAgentStatus, 5000);
}

// --- Tab Navigation ---
function switchTab(target) {
    if (!isAdmin && target !== 'excel') {
        target = 'excel';
    }

    setTabButtonStyle(dom.tabBtnConfig, target === 'config');
    setTabButtonStyle(dom.tabBtnExcel, target === 'excel');
    setTabButtonStyle(dom.tabBtnLoyalty, target === 'loyalty');
    setTabButtonStyle(dom.tabBtnUsers, target === 'users');

    if (dom.settingsForm) dom.settingsForm.style.display = target === 'config' ? 'block' : 'none';
    if (dom.excelSection) dom.excelSection.style.display = target === 'excel' ? 'block' : 'none';
    if (dom.loyaltySection) dom.loyaltySection.style.display = target === 'loyalty' ? 'block' : 'none';
    if (dom.usersSection) dom.usersSection.style.display = target === 'users' ? 'block' : 'none';

    if (target === 'excel') {
        startStatusPolling();
    } else {
        stopStatusPolling();
    }

    if (target === 'loyalty' && isAdmin && !initialLoyaltySettings) {
        loadLoyaltySettings();
    }

    if (target === 'users' && isAdmin) {
        loadUsers();
    }
}

// --- Admin System & Gemini Settings Logic ---
async function loadSystemSettings() {
    if (!isAdmin || !dom.settingsForm) return;
    dom.loadingState.style.display = 'flex';
    dom.settingsForm.style.opacity = '0.5';
    if (dom.btnSave) dom.btnSave.disabled = true;

    try {
        const data = await api.getSettings();
        initialSystemSettings = { ...data };
        populateSystemForm(data);
    } catch (err) {
        showToast(`Errore durante il caricamento delle impostazioni: ${err.message}`, 'error');
    } finally {
        dom.loadingState.style.display = 'none';
        dom.settingsForm.style.opacity = '1';
        if (dom.btnSave) dom.btnSave.disabled = false;
    }
}

function populateSystemForm(data) {
    if (!dom.inputDb) return;
    dom.inputDb.value = data.db_connection_string || '';
    dom.inputGeminiToken.value = data.api_key || '';
    dom.inputGeminiModel.value = data.codes_deduction_agent_model || '';
}

function toggleTokenVisibility() {
    if (!dom.inputGeminiToken) return;
    const isPassword = dom.inputGeminiToken.type === 'password';
    dom.inputGeminiToken.type = isPassword ? 'text' : 'password';
    dom.iconToggleToken.textContent = isPassword ? 'visibility_off' : 'visibility';
}

async function handleSaveSystemSettings(e) {
    e.preventDefault();
    if (!isAdmin) return;

    const payload = {
        db_connection_string: dom.inputDb.value.trim(),
        api_key: dom.inputGeminiToken.value.trim(),
        codes_deduction_agent_model: dom.inputGeminiModel.value.trim(),
    };

    if (!payload.db_connection_string) {
        showToast('Il campo Database non può essere vuoto.', 'error');
        dom.inputDb.focus();
        return;
    }
    if (!payload.api_key) {
        showToast('Il campo Password Gemini non può essere vuoto.', 'error');
        dom.inputGeminiToken.focus();
        return;
    }
    if (!payload.codes_deduction_agent_model) {
        showToast('Il campo Versione di gemini non può essere vuoto.', 'error');
        dom.inputGeminiModel.focus();
        return;
    }

    dom.btnSave.disabled = true;
    const originalText = dom.btnSave.innerHTML;
    dom.btnSave.innerHTML = `<span class="material-symbols-rounded" style="animation: spin 0.8s linear infinite;">sync</span> Salvataggio...`;

    try {
        const updated = await api.updateSettings(payload);
        initialSystemSettings = { ...updated };
        populateSystemForm(updated);
        showToast('Configurazioni di sistema salvate con successo.');
    } catch (err) {
        showToast(`Errore durante il salvataggio: ${err.message}`, 'error');
    } finally {
        dom.btnSave.disabled = false;
        dom.btnSave.innerHTML = originalText;
    }
}

function handleResetSystemSettings() {
    if (initialSystemSettings) {
        populateSystemForm(initialSystemSettings);
        showToast('Valori di sistema ripristinati.');
    }
}

// --- Excel Settings & Force Sync Logic (Admin & Cassa) ---
async function loadExcelSettings() {
    if (!dom.excelForm) return;
    dom.loadingState.style.display = 'flex';
    dom.excelForm.style.opacity = '0.5';
    if (dom.btnSaveExcel) dom.btnSaveExcel.disabled = true;

    try {
        const data = await api.getExcelSettings();
        initialExcelSettings = { ...data };
        populateExcelForm(data);
    } catch (err) {
        showToast(`Errore caricamento impostazioni Excel: ${err.message}`, 'error');
    } finally {
        dom.loadingState.style.display = 'none';
        dom.excelForm.style.opacity = '1';
        if (dom.btnSaveExcel) dom.btnSaveExcel.disabled = false;
    }
}

function populateExcelForm(data) {
    if (!dom.inputExcelPath) return;
    dom.inputExcelPath.value = data.excel_file_path || '';
    dom.inputExcelCol.value = (data.excel_code_column || 'N').toUpperCase();
    dom.inputExcelPhoneCol.value = (data.excel_phone_column || 'O').toUpperCase();
    dom.inputExcelStatusCol.value = (data.excel_status_column || 'P').toUpperCase();
    if (dom.inputExcelStartRow) {
        dom.inputExcelStartRow.value = data.excel_start_row != null ? data.excel_start_row : 2;
    }
}

function isValidExcelCol(val) {
    return /^[A-Z]{1,2}$/.test(val);
}

async function handleSaveExcelSettings(e) {
    e.preventDefault();

    const parsedStartRow = dom.inputExcelStartRow ? parseInt(dom.inputExcelStartRow.value, 10) : 2;

    const payload = {
        excel_file_path: dom.inputExcelPath.value.trim(),
        excel_code_column: dom.inputExcelCol.value.trim().toUpperCase(),
        excel_phone_column: dom.inputExcelPhoneCol.value.trim().toUpperCase(),
        excel_status_column: dom.inputExcelStatusCol.value.trim().toUpperCase(),
        excel_start_row: parsedStartRow,
    };

    if (!payload.excel_file_path) {
        showToast('Il campo Percorso file Excel vendite non può essere vuoto.', 'error');
        dom.inputExcelPath.focus();
        return;
    }

    if (!Number.isInteger(parsedStartRow) || parsedStartRow < 1 || parsedStartRow > 698) {
        showToast('Riga inizio lettura: inserisci un numero intero tra 1 e 698.', 'error');
        if (dom.inputExcelStartRow) dom.inputExcelStartRow.focus();
        return;
    }

    const colChecks = [
        [payload.excel_code_column, 'Colonna codice articolo', dom.inputExcelCol],
        [payload.excel_phone_column, 'Colonna numero di telefono', dom.inputExcelPhoneCol],
        [payload.excel_status_column, 'Colonna info cliente', dom.inputExcelStatusCol],
    ];
    for (const [val, label, el] of colChecks) {
        if (!isValidExcelCol(val)) {
            showToast(`${label}: inserisci una lettera di colonna valida (es. N, O, P).`, 'error');
            el.focus();
            return;
        }
    }

    const uniqueCols = new Set(colChecks.map(([v]) => v));
    if (uniqueCols.size !== colChecks.length) {
        showToast('Le 3 colonne configurate devono essere tutte distinte tra loro.', 'error');
        return;
    }

    dom.btnSaveExcel.disabled = true;
    const originalText = dom.btnSaveExcel.innerHTML;
    dom.btnSaveExcel.innerHTML = `<span class="material-symbols-rounded" style="animation: spin 0.8s linear infinite;">sync</span> Salvataggio...`;

    try {
        const updated = await api.updateExcelSettings(payload);
        initialExcelSettings = { ...updated };
        populateExcelForm(updated);
        showToast('Impostazioni Excel salvate e inviate al forwarder.');
        loadAgentStatus();
    } catch (err) {
        showToast(`Errore durante il salvataggio: ${err.message}`, 'error');
    } finally {
        dom.btnSaveExcel.disabled = false;
        dom.btnSaveExcel.innerHTML = originalText;
    }
}

function handleResetExcelSettings() {
    if (initialExcelSettings) {
        populateExcelForm(initialExcelSettings);
        showToast('Impostazioni Excel ripristinate.');
    }
}

async function loadAgentStatus() {
    if (!dom.statusReadable) return;
    try {
        const res = await api.getExcelSyncStatus();
        const edge = (res && res.data && res.data.edge_agent) || {};

        if (!edge.reported_at) {
            dom.statusReadable.textContent = 'Forwarder non connesso';
            dom.statusReadable.style.color = 'var(--text-muted)';
        } else if (edge.file_readable) {
            dom.statusReadable.textContent = 'Attivo e leggibile';
            dom.statusReadable.style.color = '#3fb950';
        } else {
            dom.statusReadable.textContent = 'File non trovato / non di oggi';
            dom.statusReadable.style.color = '#d29922';
        }

        dom.statusMonitored.textContent = edge.monitored_file || edge.configured_file || '—';
        dom.statusReported.textContent = edge.reported_at
            ? new Date(edge.reported_at).toLocaleTimeString('it-IT')
            : '—';
        dom.statusPending.textContent = String(edge.pending_commands_count ?? 0);
    } catch (err) {
        // Silent background refresh failure
    }
}

async function handleForceSync() {
    if (!dom.btnForceSync) return;
    dom.btnForceSync.disabled = true;
    const originalHtml = dom.btnForceSync.innerHTML;
    dom.btnForceSync.innerHTML = `<span class="material-symbols-rounded" style="animation: spin 0.8s linear infinite;">sync</span> Invio comando...`;

    try {
        await api.forceExcelSync();
        showToast('Comando di sincronizzazione forzata accodato per il forwarder.');
        await loadAgentStatus();
    } catch (err) {
        showToast(`Errore durante l'invio del comando: ${err.message}`, 'error');
    } finally {
        dom.btnForceSync.disabled = false;
        dom.btnForceSync.innerHTML = originalHtml;
    }
}

// --- Users Management (IAM) Logic (Admin only) ---
async function loadUsers() {
    if (!isAdmin || !dom.usersTbody) return;
    try {
        const res = await fetch('/api/v1/users');
        if (!res.ok) {
            const err = await res.json();
            throw new Error(err.detail || 'Impossibile caricare gli utenti');
        }
        usersList = await res.json();
        renderUsersTable();
    } catch (err) {
        showToast(err.message, 'error');
    }
}

function renderUsersTable() {
    if (!dom.usersTbody) return;
    dom.usersTbody.innerHTML = '';
    if (!usersList.length) {
        dom.usersTbody.innerHTML = `<tr><td colspan="4" style="padding: 16px; text-align: center; color: var(--text-muted);">Nessun utente trovato.</td></tr>`;
        return;
    }

    usersList.forEach((u) => {
        const tr = document.createElement('tr');
        tr.style.borderBottom = '1px solid var(--border-color)';

        tr.innerHTML = `
            <td style="padding: 12px 8px; font-weight: 500;">
                ${escapeHtml(u.username)}
            </td>
            <td style="padding: 12px 8px;">
                <select class="form-control user-role-select" data-user-id="${u.id}" style="padding: 4px 8px; font-size: 12px; width: auto;">
                    <option value="base" ${u.role === 'base' ? 'selected' : ''}>Base</option>
                    <option value="cassa" ${u.role === 'cassa' ? 'selected' : ''}>Cassa</option>
                    <option value="admin" ${u.role === 'admin' ? 'selected' : ''}>Admin</option>
                </select>
            </td>
            <td style="padding: 12px 8px;">
                <label style="display: flex; align-items: center; gap: 6px; cursor: pointer;">
                    <input type="checkbox" class="user-active-toggle" data-user-id="${u.id}" ${u.is_active ? 'checked' : ''}>
                    <span style="color: ${u.is_active ? '#3fb950' : '#8b949e'}; font-size: 12px;">
                        ${u.is_active ? 'Attivo' : 'Disattivato'}
                    </span>
                </label>
            </td>
            <td style="padding: 12px 8px; text-align: right;">
                <button type="button" class="btn-secondary btn-reset-user-pw" data-user-id="${u.id}" data-username="${escapeHtml(u.username)}" style="padding: 4px 10px; font-size: 12px;">
                    <span class="material-symbols-rounded" style="font-size: 16px;">key</span>
                    Imposta Password
                </button>
            </td>
        `;

        dom.usersTbody.appendChild(tr);
    });

    document.querySelectorAll('.user-role-select').forEach((sel) => {
        sel.addEventListener('change', async (e) => {
            const userId = e.target.getAttribute('data-user-id');
            const newRole = e.target.value;
            await updateUserField(userId, { role: newRole });
        });
    });

    document.querySelectorAll('.user-active-toggle').forEach((chk) => {
        chk.addEventListener('change', async (e) => {
            const userId = e.target.getAttribute('data-user-id');
            const isActive = e.target.checked;
            await updateUserField(userId, { is_active: isActive });
        });
    });

    document.querySelectorAll('.btn-reset-user-pw').forEach((btn) => {
        btn.addEventListener('click', () => {
            const userId = btn.getAttribute('data-user-id');
            const username = btn.getAttribute('data-username');
            promptResetPassword(userId, username);
        });
    });
}

async function updateUserField(userId, payload) {
    try {
        const res = await fetch(`/api/v1/users/${userId}`, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
        });

        const data = await res.json();
        if (!res.ok) {
            throw new Error(data.detail || 'Operazione non riuscita');
        }
        showToast('Profilo utente aggiornato');
        loadUsers();
    } catch (err) {
        showToast(err.message, 'error');
        loadUsers();
    }
}

function promptResetPassword(userId, username) {
    const newPass = prompt(`Inserisci la nuova password per l'utente "${username}" (minimo 4 caratteri):`);
    if (!newPass) return;
    if (newPass.length < 4) {
        alert('La password deve contenere almeno 4 caratteri.');
        return;
    }

    fetch(`/api/v1/users/${userId}/password`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ new_password: newPass }),
    })
        .then(async (res) => {
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Errore nel reset');
            showToast(`Password impostata per ${username}`);
        })
        .catch((err) => showToast(err.message, 'error'));
}

async function handleCreateUser(e) {
    e.preventDefault();
    const username = dom.newUsername.value.trim().toLowerCase();
    const password = dom.newPassword.value;
    const role = dom.newRole.value;

    if (username.length < 4 || password.length < 4) {
        showToast('Nome utente e password devono contenere almeno 4 caratteri', 'error');
        return;
    }

    try {
        const res = await fetch('/api/v1/users', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ username, password, role }),
        });

        const data = await res.json();
        if (!res.ok) {
            throw new Error(data.detail || 'Errore creazione utente');
        }

        showToast(`Utente "${username}" creato con successo`);
        dom.createUserForm.reset();
        loadUsers();
    } catch (err) {
        showToast(err.message, 'error');
    }
}

async function handleRevokeAll() {
    if (!confirm('Sei sicuro di voler disconnettere TUTTE le sessioni del punto vendita? Tutti i dispositivi (incluso questo) dovranno effettuare nuovamente il login.')) {
        return;
    }

    try {
        const res = await fetch('/api/v1/users/revoke-all', {
            method: 'POST',
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || 'Operazione fallita');
        alert('Tutte le sessioni sono state revocate. Verrai reindirizzato al login.');
        window.location.replace('/login');
    } catch (err) {
        showToast(err.message, 'error');
    }
}

function escapeHtml(str) {
    if (!str) return '';
    return str.replace(/[&<>'"]/g, (tag) => ({
        '&': '&amp;',
        '<': '&lt;',
        '>': '&gt;',
        "'": '&#39;',
        '"': '&quot;',
    }[tag] || tag));
}

// --- Admin Loyalty Program Settings Logic ---
async function loadLoyaltySettings() {
    if (!isAdmin || !dom.loyaltyForm) return;
    dom.loadingState.style.display = 'flex';
    dom.loyaltyForm.style.opacity = '0.5';
    if (dom.btnSaveLoyalty) dom.btnSaveLoyalty.disabled = true;

    try {
        const data = await api.getLoyaltySettings();
        initialLoyaltySettings = JSON.parse(JSON.stringify(data));
        populateLoyaltyForm(data);
    } catch (err) {
        showToast(`Errore caricamento impostazioni fedeltà: ${err.message}`, 'error');
    } finally {
        dom.loadingState.style.display = 'none';
        dom.loyaltyForm.style.opacity = '1';
        if (dom.btnSaveLoyalty) dom.btnSaveLoyalty.disabled = false;
    }
}

function populateLoyaltyForm(data) {
    if (!dom.loyaltyForm) return;
    dom.inputLoyaltyEuroPerPoint.value = data.earning_euro_per_point ?? 1.0;
    dom.inputLoyaltyMaxButtons.value = data.max_discount_buttons ?? 3;
    dom.inputLoyaltyBdayMult.value = data.birthday_multiplier ?? 2;
    dom.inputLoyaltyBdayDays.value = data.birthday_window_days ?? 3;
    dom.inputLoyaltyWindowSec.value = data.redemption_window_seconds ?? 120;
    dom.inputLoyaltyPendingSec.value = data.pending_confirmation_timeout_seconds ?? 120;
    dom.inputLoyaltyManualMin.value = data.manual_window_max_minutes ?? 30;
    loyaltyTiersDraft = (data.redemption_tiers || []).map((t) => ({ ...t }));
    renderLoyaltyTiersTable();
}

function formatTierNumber(val) {
    if (val === null || val === undefined || val === '') return '';
    const num = Number(val);
    if (Number.isNaN(num)) return '';
    return Number.isInteger(num) ? String(num) : String(num).replace('.', ',');
}

function updateTierBtnCounter() {
    if (!dom.tierBtnCounter || !dom.inputTierBtnLabel) return;
    const len = (dom.inputTierBtnLabel.value || '').length;
    dom.tierBtnCounter.textContent = `${len} / 20`;
    dom.tierBtnCounter.style.color = len >= 20 ? '#fcd34d' : 'var(--text-muted)';
}

function openLoyaltyTierModal(idx = null) {
    if (!dom.modalLoyaltyTier) return;
    editingLoyaltyTierIdx = idx;
    const isEdit = idx !== null && loyaltyTiersDraft[idx];
    const tier = isEdit ? loyaltyTiersDraft[idx] : null;

    if (dom.modalLoyaltyTierTitle) {
        dom.modalLoyaltyTierTitle.textContent = isEdit
            ? `Modifica Soglia: ${tier.code || ''}`
            : 'Nuova Soglia Sconto';
    }

    if (isEdit) {
        dom.inputTierCode.value = tier.code || '';
        dom.inputTierPoints.value = tier.points_required ?? '';
        dom.inputTierType.value = tier.discount_type || 'PERCENTAGE';
        dom.inputTierValue.value = tier.discount_value ?? '';
        dom.inputTierCap.value =
            tier.max_discount_amount === null || tier.max_discount_amount === undefined
                ? ''
                : tier.max_discount_amount;
        dom.inputTierBtnLabel.value = tier.button_label || '';
        dom.inputTierDisplay.value = tier.display_text || '';
        dom.inputTierActive.checked = tier.active !== false;
        if (dom.inputTierStackable) dom.inputTierStackable.checked = tier.stackable !== false;
    } else {
        const nextPts = loyaltyTiersDraft.length
            ? Math.max(...loyaltyTiersDraft.map((t) => Number(t.points_required) || 0)) + 500
            : 500;
        dom.inputTierCode.value = `TIER_${nextPts}_PCT`;
        dom.inputTierPoints.value = nextPts;
        dom.inputTierType.value = 'PERCENTAGE';
        dom.inputTierValue.value = 10;
        dom.inputTierCap.value = '';
        dom.inputTierBtnLabel.value = '';
        dom.inputTierDisplay.value = '';
        dom.inputTierActive.checked = true;
        if (dom.inputTierStackable) dom.inputTierStackable.checked = false;
    }

    updateTierBtnCounter();
    dom.modalLoyaltyTier.classList.add('active');
    setTimeout(() => dom.inputTierCode && dom.inputTierCode.focus(), 40);
}

function closeLoyaltyTierModal() {
    if (!dom.modalLoyaltyTier) return;
    dom.modalLoyaltyTier.classList.remove('active');
    editingLoyaltyTierIdx = null;
}

function renderLoyaltyTiersTable() {
    if (!dom.loyaltyTiersTbody) return;
    if (loyaltyTiersDraft.length === 0) {
        dom.loyaltyTiersTbody.innerHTML = `
            <tr>
                <td colspan="8" style="padding: 18px; text-align: center; color: var(--text-muted);">
                    Nessuna soglia di sconto configurata. Clicca "Aggiungi Soglia" per crearne una.
                </td>
            </tr>
        `;
        return;
    }

    dom.loyaltyTiersTbody.innerHTML = loyaltyTiersDraft
        .map((t, idx) => {
            const isPct = (t.discount_type || 'PERCENTAGE') === 'PERCENTAGE';
            const discLabel = isPct
                ? `${formatTierNumber(t.discount_value)}%`
                : `${formatTierNumber(t.discount_value)} €`;
            const capLabel =
                t.max_discount_amount === null || t.max_discount_amount === undefined || t.max_discount_amount === ''
                    ? '<span style="color: var(--text-muted);">Nessun limite</span>'
                    : `<strong>${formatTierNumber(t.max_discount_amount)} €</strong>`;
            const stackablePill =
                t.stackable !== false
                    ? `<span style="display:inline-flex;align-items:center;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:600;background:rgba(168,199,250,0.14);color:var(--accent);border:1px solid rgba(168,199,250,0.35);">Cumulabile</span>`
                    : `<span style="display:inline-flex;align-items:center;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:600;background:rgba(245,158,11,0.14);color:#fbbf24;border:1px solid rgba(245,158,11,0.35);">Non cumulabile</span>`;
            const statusPill =
                t.active !== false
                    ? `<span style="display:inline-flex;align-items:center;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:600;background:rgba(16,185,129,0.16);color:#34d399;border:1px solid rgba(16,185,129,0.35);">Attiva</span>`
                    : `<span style="display:inline-flex;align-items:center;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:600;background:rgba(255,255,255,0.06);color:var(--text-muted);border:1px solid var(--border-color);">Disattiva</span>`;

            return `
                <tr data-tier-idx="${idx}" style="border-bottom: 1px solid var(--border-color); cursor: pointer;">
                    <td style="padding: 10px 8px;">
                        <div style="font-family: monospace; font-weight: 600; color: var(--text-primary);">${escapeHtml(t.code || '')}</div>
                        ${t.display_text ? `<div style="font-size: 11px; color: var(--text-muted); margin-top: 2px;">${escapeHtml(t.display_text)}</div>` : ''}
                    </td>
                    <td style="padding: 10px 8px; font-weight: 600; font-variant-numeric: tabular-nums;">${t.points_required ?? 0} pt</td>
                    <td style="padding: 10px 8px; font-weight: 600; color: var(--accent);">${discLabel}</td>
                    <td style="padding: 10px 8px;">${capLabel}</td>
                    <td style="padding: 10px 8px; font-size: 12px; color: var(--text-secondary);">${escapeHtml(t.button_label || '—')}</td>
                    <td style="padding: 10px 8px; text-align: center;">${stackablePill}</td>
                    <td style="padding: 10px 8px; text-align: center;">${statusPill}</td>
                    <td style="padding: 10px 8px; text-align: right; white-space: nowrap;">
                        <button type="button" class="js-tier-edit" title="Modifica soglia" style="background: none; border: none; color: var(--accent); cursor: pointer; padding: 4px 6px;">
                            <span class="material-symbols-rounded" style="font-size: 18px;">edit</span>
                        </button>
                        <button type="button" class="js-tier-remove" title="Elimina soglia" style="background: none; border: none; color: var(--error, #f85149); cursor: pointer; padding: 4px 6px;">
                            <span class="material-symbols-rounded" style="font-size: 18px;">delete</span>
                        </button>
                    </td>
                </tr>
            `;
        })
        .join('');

    dom.loyaltyTiersTbody.querySelectorAll('tr[data-tier-idx]').forEach((tr) => {
        const idx = parseInt(tr.dataset.tierIdx, 10);
        const editBtn = tr.querySelector('.js-tier-edit');
        if (editBtn) {
            editBtn.addEventListener('click', (ev) => {
                ev.stopPropagation();
                openLoyaltyTierModal(idx);
            });
        }
        tr.addEventListener('dblclick', () => openLoyaltyTierModal(idx));

        const removeBtn = tr.querySelector('.js-tier-remove');
        if (removeBtn) {
            removeBtn.addEventListener('click', async (ev) => {
                ev.stopPropagation();
                const target = loyaltyTiersDraft[idx];
                if (!target) return;
                if (!confirm(`Vuoi eliminare la soglia "${target.code}"?`)) return;
                loyaltyTiersDraft.splice(idx, 1);
                renderLoyaltyTiersTable();
                await persistLoyaltySettings('Soglia eliminata e configurazione salvata!');
            });
        }
    });
}

function handleAddLoyaltyTier() {
    openLoyaltyTierModal(null);
}

async function handleSubmitLoyaltyTierModal(e) {
    e.preventDefault();
    const code = String(dom.inputTierCode.value || '').trim().toUpperCase();
    const points = parseInt(dom.inputTierPoints.value, 10);
    const dtype = dom.inputTierType.value || 'PERCENTAGE';
    const dval = parseFloat(String(dom.inputTierValue.value || '').replace(',', '.'));
    const rawCap = String(dom.inputTierCap.value || '').replace(',', '.').trim();
    const capVal = rawCap === '' ? null : parseFloat(rawCap);
    const btnLabel = String(dom.inputTierBtnLabel.value || '').trim();
    const dispText = String(dom.inputTierDisplay.value || '').trim();
    const isActive = Boolean(dom.inputTierActive.checked);
    const isStackable = dom.inputTierStackable ? Boolean(dom.inputTierStackable.checked) : true;

    if (!code) {
        showToast('Inserisci un codice soglia valido.', 'error');
        return;
    }
    if (!Number.isFinite(points) || points < 1) {
        showToast('I punti richiesti devono essere almeno 1.', 'error');
        return;
    }
    if (!Number.isFinite(dval) || dval <= 0) {
        showToast('Inserisci un valore sconto maggiore di zero.', 'error');
        return;
    }
    if (dtype === 'PERCENTAGE' && dval > 100) {
        showToast('La percentuale di sconto non può superare 100%.', 'error');
        return;
    }
    if (capVal !== null && (!Number.isFinite(capVal) || capVal <= 0)) {
        showToast('Il Cap max € deve essere maggiore di zero oppure lasciato vuoto.', 'error');
        return;
    }
    if (btnLabel.length > 20) {
        showToast('Il testo del bottone WhatsApp non può superare i 20 caratteri.', 'error');
        return;
    }
    const duplicateIdx = loyaltyTiersDraft.findIndex(
        (t, i) => String(t.code || '').trim().toUpperCase() === code && i !== editingLoyaltyTierIdx
    );
    if (duplicateIdx !== -1) {
        showToast(`Esiste già una soglia con codice "${code}".`, 'error');
        return;
    }

    const updatedTier = {
        code,
        points_required: points,
        discount_type: dtype,
        discount_value: dval,
        max_discount_amount: capVal,
        button_label: btnLabel,
        display_text: dispText,
        active: isActive,
        stackable: isStackable,
    };

    const previousSnapshot = JSON.parse(JSON.stringify(loyaltyTiersDraft));
    if (editingLoyaltyTierIdx !== null && loyaltyTiersDraft[editingLoyaltyTierIdx]) {
        loyaltyTiersDraft[editingLoyaltyTierIdx] = updatedTier;
    } else {
        loyaltyTiersDraft.push(updatedTier);
    }

    const ok = await persistLoyaltySettings('Soglia sconto salvata e applicata!');
    if (ok) {
        closeLoyaltyTierModal();
    } else {
        loyaltyTiersDraft = previousSnapshot;
        renderLoyaltyTiersTable();
    }
}

function handleResetLoyaltySettings() {
    if (!initialLoyaltySettings) return;
    populateLoyaltyForm(JSON.parse(JSON.stringify(initialLoyaltySettings)));
    showToast('Modifiche programma fedeltà annullate');
}

async function persistLoyaltySettings(successMsg = 'Impostazioni programma fedeltà salvate e applicate!') {
    if (!isAdmin) return false;

    const payload = {
        earning_euro_per_point: parseFloat(dom.inputLoyaltyEuroPerPoint.value) || 1.0,
        max_discount_buttons: parseInt(dom.inputLoyaltyMaxButtons.value, 10) || 3,
        birthday_multiplier: parseInt(dom.inputLoyaltyBdayMult.value, 10) || 2,
        birthday_window_days: parseInt(dom.inputLoyaltyBdayDays.value, 10) || 3,
        redemption_window_seconds: parseInt(dom.inputLoyaltyWindowSec.value, 10) || 120,
        pending_confirmation_timeout_seconds: parseInt(dom.inputLoyaltyPendingSec.value, 10) || 120,
        manual_window_max_minutes: parseInt(dom.inputLoyaltyManualMin.value, 10) || 30,
        redemption_tiers: loyaltyTiersDraft.map((t) => ({
            code: String(t.code || '').trim().toUpperCase(),
            points_required: parseInt(t.points_required, 10),
            discount_type: t.discount_type || 'PERCENTAGE',
            discount_value: parseFloat(t.discount_value),
            max_discount_amount:
                t.max_discount_amount === null || t.max_discount_amount === '' || Number.isNaN(Number(t.max_discount_amount))
                    ? null
                    : parseFloat(t.max_discount_amount),
            button_label: String(t.button_label || '').trim(),
            display_text: String(t.display_text || '').trim(),
            active: t.active !== false,
            stackable: t.stackable !== false,
        })),
    };

    if (dom.btnSaveLoyalty) dom.btnSaveLoyalty.disabled = true;
    dom.loadingState.style.display = 'flex';
    try {
        const updated = await api.updateLoyaltySettings(payload);
        initialLoyaltySettings = JSON.parse(JSON.stringify(updated));
        populateLoyaltyForm(updated);
        showToast(successMsg);
        return true;
    } catch (err) {
        showToast(err.message || 'Errore salvataggio programma fedeltà', 'error');
        return false;
    } finally {
        if (dom.btnSaveLoyalty) dom.btnSaveLoyalty.disabled = false;
        dom.loadingState.style.display = 'none';
    }
}

async function handleSaveLoyaltySettings(e) {
    e.preventDefault();
    await persistLoyaltySettings();
}

// --- Initialization ---
document.addEventListener('DOMContentLoaded', () => {
    loadExcelSettings();
    if (isAdmin) {
        loadSystemSettings();
    }

    // Tabs
    if (dom.tabBtnConfig) dom.tabBtnConfig.addEventListener('click', () => switchTab('config'));
    if (dom.tabBtnExcel) dom.tabBtnExcel.addEventListener('click', () => switchTab('excel'));
    if (dom.tabBtnLoyalty) dom.tabBtnLoyalty.addEventListener('click', () => switchTab('loyalty'));
    if (dom.tabBtnUsers) dom.tabBtnUsers.addEventListener('click', () => switchTab('users'));

    // Admin System & Gemini form
    if (dom.btnToggleToken) dom.btnToggleToken.addEventListener('click', toggleTokenVisibility);
    if (dom.settingsForm) dom.settingsForm.addEventListener('submit', handleSaveSystemSettings);
    if (dom.btnReset) dom.btnReset.addEventListener('click', handleResetSystemSettings);

    // Excel Settings & Force Sync
    if (dom.excelForm) dom.excelForm.addEventListener('submit', handleSaveExcelSettings);
    if (dom.btnResetExcel) dom.btnResetExcel.addEventListener('click', handleResetExcelSettings);
    if (dom.btnForceSync) dom.btnForceSync.addEventListener('click', handleForceSync);
    if (dom.btnRefreshAgentStatus) dom.btnRefreshAgentStatus.addEventListener('click', loadAgentStatus);

    // Admin Loyalty form & Tier Modal
    if (dom.btnAddLoyaltyTier) dom.btnAddLoyaltyTier.addEventListener('click', handleAddLoyaltyTier);
    if (dom.btnResetLoyalty) dom.btnResetLoyalty.addEventListener('click', handleResetLoyaltySettings);
    if (dom.loyaltyForm) dom.loyaltyForm.addEventListener('submit', handleSaveLoyaltySettings);
    if (dom.formLoyaltyTier) dom.formLoyaltyTier.addEventListener('submit', handleSubmitLoyaltyTierModal);
    if (dom.btnCloseLoyaltyTier) dom.btnCloseLoyaltyTier.addEventListener('click', closeLoyaltyTierModal);
    if (dom.btnCancelLoyaltyTier) dom.btnCancelLoyaltyTier.addEventListener('click', closeLoyaltyTierModal);
    if (dom.inputTierBtnLabel) dom.inputTierBtnLabel.addEventListener('input', updateTierBtnCounter);
    if (dom.modalLoyaltyTier) {
        dom.modalLoyaltyTier.addEventListener('click', (ev) => {
            if (ev.target === dom.modalLoyaltyTier) closeLoyaltyTierModal();
        });
    }
    document.addEventListener('keydown', (ev) => {
        if (ev.key === 'Escape' && dom.modalLoyaltyTier && dom.modalLoyaltyTier.classList.contains('active')) {
            closeLoyaltyTierModal();
        }
    });

    // Admin Users form
    if (dom.createUserForm) dom.createUserForm.addEventListener('submit', handleCreateUser);
    if (dom.btnRevokeAll) dom.btnRevokeAll.addEventListener('click', handleRevokeAll);

    // Initial active tab
    if (!isAdmin || window.location.hash === '#excel') {
        switchTab('excel');
    } else if (window.location.hash === '#loyalty') {
        switchTab('loyalty');
    } else {
        switchTab('config');
    }
});
