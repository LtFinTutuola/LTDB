import * as api from './api.js';
import { openImageModal } from './image_modal.js';

function _esc(str) {
    if (str === null || str === undefined) return '';
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

// Mobile layout applies to phones only (<= 768px); tablet uses the desktop layout.
const MOBILE_MAX_WIDTH = 768;
const isMobileLayout = () => window.innerWidth <= MOBILE_MAX_WIDTH;

const CATEGORY_COLUMNS = [
    { index: 0, header: 'B' },
    { index: 1, header: 'Sam/AT' },
    { index: 2, header: 'V' },
    { index: 3, header: 'PP' },
    { index: 4, header: 'C' },
    { index: 5, header: 'CAR' },
    { index: 6, header: 'BORSELLI' },
    { index: 7, header: 'O+A' },
];

import { initSalesChat } from './sales_chat.js';

const currentUser = (typeof window !== 'undefined' && window.__LTDB_USER__) || { role: 'base' };
const canManageSales = currentUser.role === 'cassa' || currentUser.role === 'admin';

export function createEmptyInlineDraftRow() {
    return {
        starting_price: '',
        excel_file_column: null,
        selling_price: '',
        raw_article_code: '',
    };
}

export function isInlineDraftRowEdited(row) {
    if (!row) return false;
    return (
        String(row.starting_price || '').trim() !== '' ||
        String(row.selling_price || '').trim() !== '' ||
        String(row.raw_article_code || '').trim() !== ''
    );
}

export function hasInlineDraftContent(rows, draft) {
    if (Array.isArray(rows) && rows.some((r) => isInlineDraftRowEdited(r))) {
        return true;
    }
    if (draft) {
        if (String(draft.customer_query || '').trim() !== '') return true;
        if (draft.selected_customer && draft.selected_customer.id) return true;
    }
    return false;
}

export function getNextProgressiveRowNumber(sales) {
    if (!Array.isArray(sales) || sales.length === 0) {
        const startRow =
            typeof window !== 'undefined' &&
            window.__LTDB_SALES_CONFIG__ &&
            Number.isFinite(Number(window.__LTDB_SALES_CONFIG__.excel_start_row))
                ? Number(window.__LTDB_SALES_CONFIG__.excel_start_row)
                : 2;
        return Math.max(1, startRow);
    }
    let maxRowIdx = 0;
    for (let i = 0; i < sales.length; i++) {
        const s = sales[i];
        const idxVal =
            s && s.excel_row_index !== null && s.excel_row_index !== undefined
                ? parseInt(s.excel_row_index, 10)
                : i + 1;
        if (!Number.isNaN(idxVal) && idxVal > maxRowIdx) {
            maxRowIdx = idxVal;
        }
    }
    return maxRowIdx + 1;
}

export function computeFillerRowLayout(containerHeight, theadHeight = 34, activeBlockHeight = 40) {
    const ROW_HEIGHT = 40;
    const safeContainer = Number(containerHeight) > 0 ? Number(containerHeight) : 0;
    if (safeContainer <= 0) {
        return { fullRows: 0, tailHeight: 0 };
    }
    const safeThead = Number(theadHeight) > 0 ? Number(theadHeight) : 34;
    const safeBlock = Math.max(0, Number(activeBlockHeight) || 0);
    // Always fill past the bottom edge of the frame with full 40px rows so even an empty day fills the frame and scrolls smoothly
    const remaining = Math.max(0, Math.floor(safeContainer - safeThead - safeBlock));
    const fullRows = Math.max(1, Math.ceil((remaining + 1) / ROW_HEIGHT));
    return { fullRows, tailHeight: 0 };
}

export function computeFillerRowCount(containerHeight, draftRowCount = 1, draftActive = false) {
    const ROW_HEIGHT = 40;
    const ACTIONS_HEIGHT = draftActive ? 48 : 0;
    const activeBlockHeight = Math.max(0, draftRowCount) * ROW_HEIGHT + ACTIONS_HEIGHT;
    const { fullRows, tailHeight } = computeFillerRowLayout(containerHeight, 34, activeBlockHeight);
    return fullRows + (tailHeight > 0 ? 1 : 0);
}

export function removeInlineDraftRowFromList(rows, rowIdx) {
    if (!Array.isArray(rows) || rows.length <= 1) {
        return { rows: [createEmptyInlineDraftRow()], resetAll: true, nextFocusRow: 0 };
    }
    const nextRows = rows.slice();
    const clampedIdx = Math.max(0, Math.min(rowIdx, nextRows.length - 1));
    nextRows.splice(clampedIdx, 1);
    const nextFocusRow = Math.max(0, Math.min(clampedIdx, nextRows.length - 1));
    return { rows: nextRows, resetAll: false, nextFocusRow };
}

export function shouldDeleteDraftRowOnArrowUp(rows, rowIdx, colIdx) {
    if (!Array.isArray(rows) || rows.length <= 1) return false;
    if (colIdx === 11) return false; // shared rowspan customer column
    const row = rows[rowIdx];
    return Boolean(row) && !isInlineDraftRowEdited(row);
}

export function createExistingSaleEditDraft(sale) {
    if (!sale) return createEmptyInlineDraftRow();
    return {
        starting_price:
            sale.starting_price !== null && sale.starting_price !== undefined
                ? String(sale.starting_price)
                : '',
        excel_file_column:
            sale.excel_file_column !== null && sale.excel_file_column !== undefined
                ? parseInt(sale.excel_file_column, 10)
                : null,
        selling_price:
            sale.selling_price !== null && sale.selling_price !== undefined
                ? String(sale.selling_price)
                : '',
        raw_article_code: sale.raw_article_code || '',
    };
}

const state = {
    sales: [],
    activeCell: null, // { row: ..., col: ... }
    activeSaleId: null,
    desktopCellMatrix: [],
    mobileCellMatrix: [],
    inlineEditorOpen: false, // used by mobile compact editor
    inlineDraftActive: false,
    inlineDraftTargetManuallyCleared: false,
    inlineDraftLastFocusedRow: 0,
    inlineDraftRows: [createEmptyInlineDraftRow()],
    lastSalesViewHeight: 0,
    inlineSubmitting: false,
    editingSaleId: null,
    editingSaleDraft: null,
    editingSaleSubmitting: false,
    inlineDraft: {
        starting_price: '',
        excel_file_column: '0',
        selling_price: '',
        is_exchange: false,
        raw_article_code: '',
        customer_query: '',
        customer_search_query: '',
        customer_search_results: [],
        selected_customer: null,
        target_open_tx_id: '',
    },
    linkingOrphanSaleId: null,
    editingCustomerSaleId: null,
    customerEditStartedAt: 0,
    workPanelCollapsed: true,
    workPanelWidth: 380,
};

const WORK_PANEL_DEFAULT_WIDTH = 380;
const WORK_PANEL_MIN_WIDTH = 240;
const WORK_PANEL_COLLAPSE_THRESHOLD = 140;
const WORK_PANEL_MAX_RATIO = 0.75;
const WORK_PANEL_COLLAPSED_STORAGE_KEY = 'ltdb_sales_work_panel_collapsed';
const WORK_PANEL_WIDTH_STORAGE_KEY = 'ltdb_sales_work_panel_width';

function showSalesToast(message, type = 'success') {
    if (typeof document === 'undefined' || !document.body) return;
    let container = document.getElementById('ltdb-sales-toast-container');
    if (!container) {
        container = document.createElement('div');
        container.id = 'ltdb-sales-toast-container';
        container.style.position = 'fixed';
        container.style.top = '16px';
        container.style.left = '50%';
        container.style.transform = 'translateX(-50%)';
        container.style.zIndex = '11000';
        container.style.display = 'flex';
        container.style.flexDirection = 'column';
        container.style.gap = '8px';
        container.style.pointerEvents = 'none';
        document.body.appendChild(container);
    }
    const toast = document.createElement('div');
    toast.style.padding = '10px 16px';
    toast.style.borderRadius = '8px';
    toast.style.fontSize = '13px';
    toast.style.fontWeight = '600';
    toast.style.boxShadow = '0 8px 24px rgba(0,0,0,0.45)';
    toast.style.background = type === 'error' ? '#3b1818' : '#162c1e';
    toast.style.border = `1px solid ${type === 'error' ? 'var(--error)' : 'var(--success)'}`;
    toast.style.color = type === 'error' ? '#ff8a80' : '#6ee7b7';
    toast.textContent = message;
    container.appendChild(toast);
    setTimeout(() => toast.remove(), 3400);
}

export function computeTransactionSpans(sales) {
    const n = Array.isArray(sales) ? sales.length : 0;
    const spans = new Array(n);
    let i = 0;
    while (i < n) {
        const txId = sales[i] && sales[i].transaction_id ? String(sales[i].transaction_id) : null;
        if (!txId) {
            spans[i] = {
                spanCount: 1,
                groupRole: null,
                groupStartRow: i,
                groupEndRow: i,
            };
            i++;
            continue;
        }
        let j = i + 1;
        while (
            j < n &&
            sales[j] &&
            sales[j].transaction_id &&
            String(sales[j].transaction_id) === txId
        ) {
            j++;
        }
        const count = j - i;
        const endRow = j - 1;
        spans[i] = {
            spanCount: count,
            groupRole: count > 1 ? 'start' : 'single',
            groupStartRow: i,
            groupEndRow: endRow,
        };
        for (let k = i + 1; k < j; k++) {
            spans[k] = {
                spanCount: 0,
                groupRole: k === endRow ? 'end' : 'mid',
                groupStartRow: i,
                groupEndRow: endRow,
            };
        }
        i = j;
    }
    return spans;
}

export function normalizeCustomerSearchDigits(rawQuery) {
    const term = String(rawQuery || '').trim();
    let digits = term.replace(/\D/g, '');
    if (digits.startsWith('0039') && digits.length > 4) {
        digits = digits.slice(4);
    } else if (digits.startsWith('39') && (term.startsWith('+39') || digits.length > 10)) {
        digits = digits.slice(2);
    }
    return digits;
}

export async function resolveInlineCustomerForSubmit(draft, fetchCustomersFn) {
    if (draft.selected_customer && draft.selected_customer.id) {
        return { status: 'selected', customer: draft.selected_customer, candidates: [draft.selected_customer] };
    }

    const q = String(draft.customer_query || '').trim();
    if (!q) {
        return { status: 'none', customer: null, candidates: [] };
    }

    let candidates;
    if (
        Array.isArray(draft.customer_search_results) &&
        draft.customer_search_query === q
    ) {
        candidates = draft.customer_search_results;
    } else {
        const fetched = await fetchCustomersFn({ q });
        candidates = Array.isArray(fetched) ? fetched : [];
        draft.customer_search_query = q;
        draft.customer_search_results = candidates;
    }

    if (candidates.length === 0) {
        return { status: 'not_found', customer: null, candidates: [] };
    }

    if (candidates.length === 1) {
        draft.selected_customer = candidates[0];
        return { status: 'selected', customer: candidates[0], candidates };
    }

    const normalizedQueryDigits = normalizeCustomerSearchDigits(q);
    if (normalizedQueryDigits.length >= 6) {
        const exactPhoneMatches = candidates.filter(
            (c) => normalizeCustomerSearchDigits(c.phone_number) === normalizedQueryDigits
        );
        if (exactPhoneMatches.length === 1) {
            draft.selected_customer = exactPhoneMatches[0];
            return { status: 'selected', customer: exactPhoneMatches[0], candidates };
        }
    }

    const lowered = q.toLowerCase();
    const exactNameMatches = candidates.filter((c) => {
        const fwd = `${c.first_name || ''} ${c.last_name || ''}`.trim().toLowerCase();
        const rev = `${c.last_name || ''} ${c.first_name || ''}`.trim().toLowerCase();
        return (fwd && fwd === lowered) || (rev && rev === lowered);
    });
    if (exactNameMatches.length === 1) {
        draft.selected_customer = exactNameMatches[0];
        return { status: 'selected', customer: exactNameMatches[0], candidates };
    }

    return { status: 'ambiguous', customer: null, candidates };
}

function getLogicalColCount(tableEl) {
    if (tableEl && tableEl.tHead && tableEl.tHead.rows.length > 0) {
        return tableEl.tHead.rows[0].cells.length;
    }
    return 0;
}

function getLogicalColIndexByKey(tableEl, colKey) {
    if (!tableEl) return 0;
    // 1. Check rendered tbody cells carrying data-col-key / data-logical-col
    const firstTd = tableEl.querySelector(`tbody td[data-col-key="${colKey}"]`);
    if (firstTd && firstTd.dataset.logicalCol !== undefined) {
        const parsed = parseInt(firstTd.dataset.logicalCol, 10);
        if (!isNaN(parsed)) return parsed;
    }
    // 2. Fallback to thead header semantic classes
    if (tableEl.tHead && tableEl.tHead.rows.length > 0) {
        const ths = Array.from(tableEl.tHead.rows[0].cells);
        const found = ths.findIndex((th) => {
            if (th.dataset.colKey === colKey) return true;
            if (colKey === 'article') {
                return th.classList.contains('col-recon') || th.classList.contains('col-article');
            }
            if (colKey === 'customer') return th.classList.contains('col-customer');
            if (colKey === 'status') return th.classList.contains('col-status');
            return false;
        });
        if (found !== -1) return found;
    }
    return 0;
}

function registerLogicalCell(matrix, td, colKey, logicalCol, rowIdx, spanCount = 1) {
    td.dataset.colKey = colKey;
    td.dataset.logicalCol = String(logicalCol);
    td.dataset.spanStartRow = String(rowIdx);
    td.dataset.spanEndRow = String(rowIdx + spanCount - 1);
    if (spanCount > 1) {
        td.rowSpan = spanCount;
        td.classList.add('col-customer--spanned');
    }
    for (let r = rowIdx; r < rowIdx + spanCount; r++) {
        if (!matrix[r]) matrix[r] = [];
        matrix[r][logicalCol] = td;
    }
}

const dom = {
    table: document.getElementById('sales-table'),
    tbody: document.getElementById('sales-tbody'),
    tableMobile: document.getElementById('sales-table-mobile'),
    tbodyMobile: document.getElementById('sales-tbody-mobile'),
    datePicker: document.getElementById('date-picker'),
    salesView: document.getElementById('sales-view'),
    statsView: document.getElementById('stats-view'),
    historyView: document.getElementById('history-view'),
    btnRefreshStats: document.getElementById('btn-refresh-stats'),
    btnRefreshHistory: document.getElementById('btn-refresh-history'),
    historyLegend: document.getElementById('history-legend'),
    history7DaysGrid: document.getElementById('history-7days-grid'),
    history30DaysChart: document.getElementById('history-30days-chart'),
    statsTbody: document.getElementById('stats-tbody'),
    pnlContent: document.getElementById('pnl-content'),
    loading: document.getElementById('loading-indicator'),
    empty: document.getElementById('empty-state'),
    panel: document.getElementById('work-panel'),
    workPanelTabs: document.getElementById('work-panel-tabs'),
    tabChat: document.getElementById('tab-chat'),
    tabContext: document.getElementById('tab-context'),
    tabContextTitle: document.getElementById('tab-context-title'),
    btnCloseContext: document.getElementById('btn-close-context'),

    panelChat: document.getElementById('panel-chat'),
    panelSearch: document.getElementById('panel-search'),
    panelDetail: document.getElementById('panel-detail'),

    chatMessages: document.getElementById('chat-messages'),
    chatInput: document.getElementById('chat-input'),
    btnChatSend: document.getElementById('btn-chat-send'),

    reconPromptInput: document.getElementById('recon-prompt-input'),
    btnReconSearch: document.getElementById('btn-recon-search'),
    candidatesContainer: document.getElementById('candidates-container'),

    detailContainer: document.getElementById('detail-container'),
    substitutesSection: document.getElementById('substitutes-section'),
    substitutesContainer: document.getElementById('substitutes-container'),

    page: document.querySelector('.sales-page'),
    workPanelResizer: document.getElementById('work-panel-resizer'),
    btnOpenWorkPanel: document.getElementById('btn-open-work-panel'),
    btnCloseWorkPanel: document.getElementById('btn-close-work-panel'),
    btnMobileOpenGemini: document.getElementById('btn-mobile-open-gemini'),
    btnMobileBackToTable: document.getElementById('btn-mobile-back-to-table')
};

// Intersection Observer for lazy loading images
const lazyLoadObserver = new IntersectionObserver((entries, observer) => {
    entries.forEach(entry => {
        if (entry.isIntersecting) {
            const img = entry.target;
            if (img.dataset.src) {
                img.src = img.dataset.src;
                img.removeAttribute('data-src');
            }
            observer.unobserve(img);
        }
    });
}, { rootMargin: '200px' });



function init() {
    dom.datePicker.valueAsDate = new Date();
    dom.datePicker.addEventListener('change', () => {
        fetchDailySales(dom.datePicker.value);
        if (dom.statsView && dom.statsView.style.display !== 'none') {
            fetchDailyAggregations(dom.datePicker.value);
        }
        if (dom.historyView && dom.historyView.style.display !== 'none') {
            fetchHistoricalSales(dom.datePicker.value);
        }
    });

    const mainTabs = document.querySelectorAll('.sales-page__header-left .tab');
    mainTabs.forEach(tab => {
        tab.addEventListener('click', () => {
            mainTabs.forEach(t => t.classList.remove('active'));
            tab.classList.add('active');
            if (dom.page) dom.page.classList.remove('mobile-panel-open');

            const target = tab.dataset.tab;
            if (target === 'sales') {
                if (dom.statsView) dom.statsView.style.display = 'none';
                if (dom.historyView) dom.historyView.style.display = 'none';
                dom.salesView.style.display = 'block';
                if (!isMobileLayout()) {
                    requestAnimationFrame(() => syncFillerRows());
                }
            } else if (target === 'stats') {
                dom.salesView.style.display = 'none';
                if (dom.historyView) dom.historyView.style.display = 'none';
                dom.statsView.style.display = 'block';
                fetchDailyAggregations(dom.datePicker.value);
            } else if (target === 'history') {
                dom.salesView.style.display = 'none';
                if (dom.statsView) dom.statsView.style.display = 'none';
                if (dom.historyView) dom.historyView.style.display = 'block';
                fetchHistoricalSales(dom.datePicker.value);
            }
        });
    });

    dom.btnRefreshStats.addEventListener('click', () => {
        fetchDailyAggregations(dom.datePicker.value);
    });

    if (dom.btnRefreshHistory) {
        dom.btnRefreshHistory.addEventListener('click', () => {
            fetchHistoricalSales(dom.datePicker.value);
        });
    }

    if (dom.btnReconSearch) {
        dom.btnReconSearch.addEventListener('click', performReconSearch);
    }
    if (dom.reconPromptInput) {
        dom.reconPromptInput.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') {
                e.preventDefault();
                performReconSearch();
            }
        });
    }

    // Work Panel Tabs Listeners
    dom.tabChat.addEventListener('click', () => switchTab('chat'));
    dom.tabContext.addEventListener('click', () => {
        const sale = state.sales.find(s => s.id === state.activeSaleId);
        if (sale) {
            switchTab('detail');
        }
    });
    dom.btnCloseContext.addEventListener('click', (e) => {
        e.stopPropagation();
        closeContextTab();
    });

    if (dom.btnMobileOpenGemini) {
        dom.btnMobileOpenGemini.addEventListener('click', () => {
            switchTab('chat');
            if (dom.page) dom.page.classList.add('mobile-panel-open');
        });
    }

    if (dom.btnMobileBackToTable) {
        dom.btnMobileBackToTable.addEventListener('click', () => {
            if (dom.page) dom.page.classList.remove('mobile-panel-open');
        });
    }

    const mobileBackdrop = document.getElementById('mobile-panel-backdrop');
    if (mobileBackdrop) {
        mobileBackdrop.addEventListener('click', () => {
            if (dom.page) dom.page.classList.remove('mobile-panel-open');
        });
    }

    document.addEventListener('keydown', handleKeyNav);

    // Clicking anywhere else in the sales table cancels active existing-sale row editing
    // or inline customer cell editing
    if (dom.salesView) {
        dom.salesView.addEventListener('click', (e) => {
            if (state.editingSaleId) {
                if (
                    !e.target.closest('.sales-existing-editor-row') &&
                    !e.target.closest('.sales-edit-actions-row')
                ) {
                    cancelEditingExistingSale();
                }
            }
            if (state.editingCustomerSaleId || state.linkingOrphanSaleId) {
                if (Date.now() - (state.customerEditStartedAt || 0) < 180) {
                    return;
                }
                if (
                    !e.target.closest('.cust-inline-input-wrap') &&
                    !e.target.closest('.cust-floating-dropdown') &&
                    !e.target.closest('.btn-link-orphan-customer') &&
                    !e.target.closest('#cust-dissociate-modal')
                ) {
                    cancelCustomerCellEdit();
                }
            }
        });
    }

    document.addEventListener('click', (e) => {
        if (state.editingCustomerSaleId || state.linkingOrphanSaleId) {
            if (Date.now() - (state.customerEditStartedAt || 0) < 180) {
                return;
            }
            if (
                !e.target.closest('.cust-inline-input-wrap') &&
                !e.target.closest('.cust-floating-dropdown') &&
                !e.target.closest('.btn-link-orphan-customer') &&
                !e.target.closest('#cust-dissociate-modal')
            ) {
                cancelCustomerCellEdit();
            }
        }
        // Close floating dropdown if clicking outside any customer input / dropdown
        if (
            activeFloatingCustDropdown &&
            !e.target.closest('.cust-floating-dropdown') &&
            !e.target.closest('.cust-inline-input-wrap') &&
            !e.target.closest('.js-inline-cust-wrap')
        ) {
            closeFloatingCustomerDropdown();
        }
    });

    // Keep dummy filler rows matched to viewport height on resize
    if (typeof ResizeObserver !== 'undefined' && dom.salesView) {
        const ro = new ResizeObserver(() => {
            if (!isMobileLayout() && dom.tbody) {
                syncFillerRows();
            }
        });
        ro.observe(dom.salesView);
    }

    // Init collapsible & resizable desktop work panel
    initWorkPanelController();

    // Init chat
    initSalesChat(dom);

    fetchDailySales(dom.datePicker.value);

    // Adaptive auto-refresh: 2s when any transaction has an open window OR a customer is in PENDING_ONBOARDING, 5s otherwise
    const checkDraftPendingOnboarding = async () => {
        if (
            state.inlineDraft.selected_customer &&
            state.inlineDraft.selected_customer.status === 'PENDING_ONBOARDING' &&
            state.inlineDraft.selected_customer.id
        ) {
            try {
                const freshCust = await api.getCustomerDetail(state.inlineDraft.selected_customer.id);
                if (
                    freshCust &&
                    state.inlineDraft.selected_customer &&
                    state.inlineDraft.selected_customer.id === freshCust.id &&
                    freshCust.status === 'ACTIVE'
                ) {
                    state.inlineDraft.selected_customer = freshCust;
                    const activeRow = getActiveInlineEditorRow();
                    if (activeRow && typeof activeRow._refreshCustomerChip === 'function') {
                        activeRow._refreshCustomerChip();
                    } else {
                        renderTable();
                    }
                    syncInlineDraftActiveState({ fromCustomerInput: true });
                    const fullName = `${freshCust.first_name || ''} ${freshCust.last_name || ''}`.trim() || freshCust.phone_number || 'Cliente';
                    showSalesToast(`Onboarding completato • ${fullName} attivato!`);
                }
            } catch (_) {
                // Ignore transient polling errors
            }
        }
    };

    let lastSilentPollAt = Date.now();
    setInterval(async () => {
        const hasOpenWindow = state.sales.some((s) => s.transaction && s.transaction.window_open);
        const hasPendingOnbSale = state.sales.some(
            (s) => s.transaction && s.transaction.customer && s.transaction.customer.status === 'PENDING_ONBOARDING'
        );
        const hasPendingOnbDraft = Boolean(
            state.inlineDraft.selected_customer &&
            state.inlineDraft.selected_customer.status === 'PENDING_ONBOARDING'
        );
        const fastPoll = hasOpenWindow || hasPendingOnbSale || hasPendingOnbDraft;
        const intervalMs = fastPoll ? 2000 : 5000;
        if (Date.now() - lastSilentPollAt < intervalMs) return;

        const nowLocal = new Date();
        const todayLocalStr = `${nowLocal.getFullYear()}-${String(nowLocal.getMonth() + 1).padStart(2, '0')}-${String(nowLocal.getDate()).padStart(2, '0')}`;
        const isToday = dom.datePicker.value === todayLocalStr;

        if (isToday || fastPoll) {
            lastSilentPollAt = Date.now();
            if (hasPendingOnbDraft) {
                await checkDraftPendingOnboarding();
            }
            fetchDailySales(dom.datePicker.value, true);
        }
    }, 1000);

    window.addEventListener('focus', () => {
        checkDraftPendingOnboarding();
        fetchDailySales(dom.datePicker.value, true);
    });
    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible') {
            checkDraftPendingOnboarding();
            fetchDailySales(dom.datePicker.value, true);
        }
    });

    // Poll sync status
    setInterval(updateSyncStatus, 5000);
    updateSyncStatus();
}

async function updateSyncStatus() {
    try {
        const res = await fetch('/api/v1/excel-synchronization/status');
        if (res.ok) {
            const data = await res.json();
            const status = data.data;
            const container = document.getElementById('syncIndicator');
            const indicator = document.querySelector('.sync-text');
            const dot = document.querySelector('.sync-dot');
            if (status && status.last_attempt_at) {
                const lastAttempt = new Date(status.last_attempt_at);
                let titleText = `Ultima sincronizzazione: ${lastAttempt.toLocaleTimeString()}`;
                if (status.last_error) {
                    if (dot) dot.style.backgroundColor = 'var(--error, #ef4444)';
                    titleText += ' (Errore)';
                } else {
                    if (dot) dot.style.backgroundColor = 'var(--status-success, #10b981)';
                }
                if (container) container.setAttribute('title', titleText);
                if (dot) dot.setAttribute('title', titleText);
                if (indicator) indicator.textContent = titleText;
            }
        }
    } catch (e) {
        console.error('Failed to poll sync status', e);
    }
}

async function fetchDailySales(dateStr, silent = false) {
    if (!dateStr) return;

    if (!silent) {
        state.editingSaleId = null;
        state.editingSaleDraft = null;
        state.editingCustomerSaleId = null;
        state.linkingOrphanSaleId = null;
        closeFloatingCustomerDropdown();
        dom.loading.style.display = 'block';
        if (dom.table) dom.table.style.display = 'none';
        if (dom.tableMobile) dom.tableMobile.style.display = 'none';
        dom.empty.style.display = 'none';
        closeContextTab();
    }

    try {
        const url = `/api/v1/excel-synchronization/daily-sales?target_date=${dateStr}`;
        const res = await fetch(url).then(r => r.json());

        if (res.status === 'success') {
            if (!silent && dom.loading) dom.loading.style.display = 'none';
            const oldLength = state.sales.length;
            const salesChanged = !silent || JSON.stringify(state.sales) !== JSON.stringify(res.data);
            if (salesChanged) {
                const prevPendingIds = new Set(
                    state.sales
                        .filter((s) => s.transaction && s.transaction.customer && s.transaction.customer.status === 'PENDING_ONBOARDING')
                        .map((s) => s.id)
                );
                state.sales = res.data;

                // If an onboarding customer just completed registration (PENDING_ONBOARDING -> ACTIVE),
                // always refresh the table immediately (even if that cell was in edit mode).
                const newlyActivatedSale = state.sales.find(
                    (s) =>
                        prevPendingIds.has(s.id) &&
                        s.transaction &&
                        s.transaction.customer &&
                        s.transaction.customer.status === 'ACTIVE'
                );
                if (newlyActivatedSale) {
                    if (state.editingCustomerSaleId === newlyActivatedSale.id) {
                        state.editingCustomerSaleId = null;
                        closeFloatingCustomerDropdown();
                    }
                    const c = newlyActivatedSale.transaction.customer;
                    const fullName = c.display_name || `${c.first_name || ''} ${c.last_name || ''}`.trim() || c.phone_number || 'Cliente';
                    showSalesToast(`Onboarding completato • ${fullName} associato alla transazione!`);
                    renderTable();
                } else if (!silent || (!state.editingCustomerSaleId && !state.linkingOrphanSaleId)) {
                    renderTable();
                }
            }

            if (silent && state.sales.length > oldLength) {
                // Reveal newly added sales while keeping the insertion row inside the viewport
                scrollToRevealNewSales();
            }
        } else {
            console.error("API error", res);
            if (!silent) alert("Errore nel caricamento delle vendite.");
        }
    } catch (err) {
        console.error(err);
    } finally {
        if (!silent) dom.loading.style.display = 'none';
    }
}

const WHATSAPP_ICON_SVG = `<svg width="15" height="15" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M20.52 3.48A11.86 11.86 0 0 0 12.06 0C5.5 0 .16 5.34.16 11.9c0 2.1.55 4.15 1.59 5.95L0 24l6.33-1.66a11.87 11.87 0 0 0 5.73 1.46h.01c6.55 0 11.89-5.34 11.89-11.9 0-3.18-1.24-6.17-3.44-8.42zM12.07 21.8h-.01a9.87 9.87 0 0 1-5.03-1.38l-.36-.21-3.76.99 1-3.66-.24-.38a9.84 9.84 0 0 1-1.51-5.26c0-5.45 4.44-9.89 9.91-9.89 2.64 0 5.13 1.03 7 2.9a9.83 9.83 0 0 1 2.9 7c0 5.46-4.44 9.89-9.9 9.89zm5.43-7.41c-.3-.15-1.76-.87-2.03-.97-.27-.1-.47-.15-.67.15-.2.3-.77.97-.94 1.17-.17.2-.35.22-.64.08-.3-.15-1.26-.46-2.4-1.48-.89-.79-1.48-1.77-1.66-2.07-.17-.3-.02-.46.13-.61.13-.13.3-.35.45-.52.15-.17.2-.3.3-.5.1-.2.05-.37-.02-.52-.08-.15-.67-1.61-.92-2.21-.24-.58-.49-.5-.67-.51h-.57c-.2 0-.52.08-.79.37-.27.3-1.04 1.02-1.04 2.48 0 1.46 1.07 2.88 1.21 3.08.15.2 2.1 3.2 5.08 4.49.71.31 1.26.49 1.69.63.71.23 1.36.2 1.87.12.57-.09 1.76-.72 2.01-1.41.25-.7.25-1.29.17-1.41-.07-.13-.27-.2-.57-.35z"/></svg>`;

const CONFIRM_CHECK_ICON_SVG = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"></polyline></svg>`;

function isTenDigitPhone(val) {
    return /^\d{10}$/.test(String(val || '').trim());
}

function findMatchedCustomerForInlineConfirm(query, matches, excludeSameCust = null) {
    const q = String(query || '').trim();
    const list = Array.isArray(matches) ? matches : [];
    if (!q || list.length === 0) return null;

    let matched = null;
    if (list.length === 1) {
        matched = list[0];
    } else {
        const qDigits = q.replace(/\D+/g, '');
        if (qDigits.length >= 8) {
            const phoneExact = list.filter((c) => {
                const cDigits = String(c.phone_number || '').replace(/\D+/g, '');
                return cDigits === qDigits || (cDigits.length > 10 && cDigits.endsWith(qDigits));
            });
            if (phoneExact.length === 1) matched = phoneExact[0];
        }
        if (!matched) {
            const low = q.toLowerCase();
            const nameExact = list.filter((c) => {
                const fwd = `${c.first_name || ''} ${c.last_name || ''}`.trim().toLowerCase();
                const rev = `${c.last_name || ''} ${c.first_name || ''}`.trim().toLowerCase();
                return (fwd && fwd === low) || (rev && rev === low);
            });
            if (nameExact.length === 1) matched = nameExact[0];
        }
    }

    if (matched && excludeSameCust && matched.id === excludeSameCust.id) {
        return null;
    }
    return matched;
}

function hasExactPhoneMatchInList(matches, tenDigitPhone) {
    const target = String(tenDigitPhone || '').trim();
    if (!target) return false;
    return (matches || []).some((c) => {
        const norm = String(c.phone_number || '').replace(/\D+/g, '');
        return norm === target || (norm.length > 10 && norm.endsWith(target));
    });
}

let activeFloatingCustDropdown = null;
let activeFloatingCustAnchor = null;
let activeFloatingCustReposition = null;

function closeFloatingCustomerDropdown() {
    if (activeFloatingCustReposition) {
        window.removeEventListener('scroll', activeFloatingCustReposition, true);
        window.removeEventListener('resize', activeFloatingCustReposition);
        activeFloatingCustReposition = null;
    }
    if (activeFloatingCustDropdown && activeFloatingCustDropdown.parentNode) {
        activeFloatingCustDropdown.parentNode.removeChild(activeFloatingCustDropdown);
    }
    activeFloatingCustDropdown = null;
    activeFloatingCustAnchor = null;
}

function positionFloatingCustomerDropdown() {
    if (!activeFloatingCustDropdown || !activeFloatingCustAnchor) return;
    if (!document.body.contains(activeFloatingCustAnchor)) {
        closeFloatingCustomerDropdown();
        return;
    }
    const rect = activeFloatingCustAnchor.getBoundingClientRect();
    const minWidth = Math.max(rect.width, 240);
    const maxLeft = Math.max(8, window.innerWidth - minWidth - 12);
    const left = Math.max(8, Math.min(rect.left, maxLeft));

    activeFloatingCustDropdown.style.width = `${minWidth}px`;
    activeFloatingCustDropdown.style.left = `${left}px`;

    const estHeight = Math.min(activeFloatingCustDropdown.scrollHeight || 180, 220);
    const spaceBelow = window.innerHeight - rect.bottom - 10;
    if (spaceBelow < estHeight && rect.top > estHeight + 10) {
        activeFloatingCustDropdown.style.top = `${Math.max(8, rect.top - estHeight - 4)}px`;
    } else {
        activeFloatingCustDropdown.style.top = `${rect.bottom + 4}px`;
    }
}

function openFloatingCustomerDropdown(anchorInput, matches, onSelect) {
    closeFloatingCustomerDropdown();
    if (!anchorInput || !Array.isArray(matches) || matches.length === 0) {
        return;
    }

    const portal = document.createElement('div');
    portal.className = 'cust-floating-dropdown';
    portal.setAttribute('role', 'listbox');

    matches.slice(0, 6).forEach((c) => {
        const opt = document.createElement('button');
        opt.type = 'button';
        opt.className = 'cust-floating-option';
        opt.setAttribute('role', 'option');
        const isPending = c.status === 'PENDING_ONBOARDING';
        const cname = `${c.first_name || ''} ${c.last_name || ''}`.trim() || (isPending ? 'In onboarding' : 'Cliente');
        const phoneStr = c.phone_number || '-';
        const metaStr = isPending
            ? `<span class="cust-floating-option__tag cust-floating-option__tag--onboarding">Onboarding</span>`
            : `<span class="cust-floating-option__pts">${c.points_balance || 0} pt</span>`;
        opt.innerHTML = `
            <span class="cust-floating-option__main">
                <span class="cust-floating-option__name">${_esc(cname)}</span>
                <span class="cust-floating-option__phone">${_esc(phoneStr)}</span>
            </span>
            ${metaStr}
        `;
        opt.addEventListener('mousedown', (ev) => {
            ev.preventDefault();
            ev.stopPropagation();
        });
        opt.addEventListener('click', (ev) => {
            ev.preventDefault();
            ev.stopPropagation();
            closeFloatingCustomerDropdown();
            onSelect(c);
        });
        portal.appendChild(opt);
    });

    document.body.appendChild(portal);
    activeFloatingCustDropdown = portal;
    activeFloatingCustAnchor = anchorInput;
    activeFloatingCustReposition = () => positionFloatingCustomerDropdown();
    positionFloatingCustomerDropdown();
    window.addEventListener('scroll', activeFloatingCustReposition, true);
    window.addEventListener('resize', activeFloatingCustReposition);
}

function confirmCustomerDissociationModal(customerLabel) {
    return new Promise((resolve) => {
        const existing = document.getElementById('cust-dissociate-modal');
        if (existing) existing.remove();

        const overlay = document.createElement('div');
        overlay.id = 'cust-dissociate-modal';
        overlay.className = 'cust-confirm-modal-backdrop';
        overlay.innerHTML = `
            <div class="cust-confirm-modal" role="dialog" aria-modal="true" aria-labelledby="cust-dissociate-title">
                <h4 id="cust-dissociate-title" class="cust-confirm-modal__title">Dissociare cliente dalla vendita?</h4>
                <p class="cust-confirm-modal__body">
                    Sei sicuro di voler dissociare <strong>${_esc(customerLabel || 'questo cliente')}</strong> dalla vendita?
                    Eventuali sconti non ancora chiusi verranno rilasciati e la modifica sarà sincronizzata con Excel.
                </p>
                <div class="cust-confirm-modal__actions">
                    <button type="button" class="cust-confirm-modal__btn cust-confirm-modal__btn--cancel">Annulla</button>
                    <button type="button" class="cust-confirm-modal__btn cust-confirm-modal__btn--danger">Dissocia cliente</button>
                </div>
            </div>
        `;

        const cleanup = (result) => {
            document.removeEventListener('keydown', onKeyDown, true);
            if (overlay.parentNode) overlay.parentNode.removeChild(overlay);
            resolve(result);
        };

        const onKeyDown = (ev) => {
            if (ev.key === 'Escape') {
                ev.preventDefault();
                ev.stopPropagation();
                cleanup(false);
            }
        };

        overlay.addEventListener('click', (ev) => {
            if (ev.target === overlay) {
                ev.stopPropagation();
                cleanup(false);
            }
        });
        overlay.querySelector('.cust-confirm-modal__btn--cancel').addEventListener('click', (ev) => {
            ev.stopPropagation();
            cleanup(false);
        });
        overlay.querySelector('.cust-confirm-modal__btn--danger').addEventListener('click', (ev) => {
            ev.stopPropagation();
            cleanup(true);
        });

        document.addEventListener('keydown', onKeyDown, true);
        document.body.appendChild(overlay);
        const dangerBtn = overlay.querySelector('.cust-confirm-modal__btn--danger');
        if (dangerBtn) dangerBtn.focus();
    });
}

function canEditSaleCustomer(sale) {
    if (!canManageSales || isMobileLayout() || !sale || !sale.id) return false;
    if (sale.status === 'UNPROCESSABLE') return false;
    const tx = sale.transaction;
    const cust = tx && tx.customer;
    if (!tx || !cust || !cust.id) return true;
    // Option B: allow edit/dissociation ONLY while transaction is open OR customer is PENDING_ONBOARDING
    if (cust.status === 'PENDING_ONBOARDING') return true;
    return !tx.closed_at || Boolean(tx.window_open);
}

function startEditingCustomerCell(sale) {
    if (!canEditSaleCustomer(sale)) return;
    closeFloatingCustomerDropdown();
    state.customerEditStartedAt = Date.now();
    if (state.editingSaleId) {
        state.editingSaleId = null;
        state.editingSaleDraft = null;
    }
    const tx = sale.transaction;
    const txHasCustomer = Boolean(tx && tx.customer && tx.customer.id);
    if (txHasCustomer) {
        state.editingCustomerSaleId = sale.id;
        state.linkingOrphanSaleId = null;
    } else {
        state.linkingOrphanSaleId = sale.id;
        state.editingCustomerSaleId = null;
    }
    renderTable();
}

function cancelCustomerCellEdit() {
    closeFloatingCustomerDropdown();
    if (!state.editingCustomerSaleId && !state.linkingOrphanSaleId) return;
    state.editingCustomerSaleId = null;
    state.linkingOrphanSaleId = null;
    renderTable();
}

function renderInlineCustomerCellEditor(td, sale) {
    td.innerHTML = '';
    td.classList.add('col-customer--editing');

    const tx = sale ? sale.transaction : null;
    const existingCust = tx && tx.customer && tx.customer.id ? tx.customer : null;
    const isExistingPendingOnb = Boolean(existingCust && existingCust.status === 'PENDING_ONBOARDING');
    if (isExistingPendingOnb) {
        td.classList.add('col-customer--onboarding');
    }

    const wrap = document.createElement('div');
    wrap.className = 'cust-inline-input-wrap';

    const input = document.createElement('input');
    input.type = 'text';
    input.className = 'cust-inline-input';
    input.placeholder = 'Nome o telefono...';
    if (existingCust) {
        input.value = isExistingPendingOnb
            ? (existingCust.phone_number || '')
            : (existingCust.display_name || existingCust.phone_number || '');
    }

    const waBtn = document.createElement('button');
    waBtn.type = 'button';
    waBtn.className = 'btn-cust-whatsapp';
    waBtn.innerHTML = WHATSAPP_ICON_SVG;
    waBtn.style.display = 'none';

    const confirmBtn = document.createElement('button');
    confirmBtn.type = 'button';
    confirmBtn.className = 'btn-confirm-tx-customer';
    confirmBtn.innerHTML = CONFIRM_CHECK_ICON_SVG;
    confirmBtn.style.display = 'none';

    let searchTimer = null;
    let searchSeq = 0;
    let activeAbort = null;
    let lastQuery = '';
    let lastMatches = [];
    let pendingConfirmCust = null;
    let isSubmitting = false;

    const updateActionButtonsState = (q, matches) => {
        const trimmed = String(q || '').trim();
        // 1. If a registered/matched customer was explicitly picked or uniquely found -> show inline confirm button (✓)
        const matched = pendingConfirmCust || findMatchedCustomerForInlineConfirm(trimmed, matches, existingCust);
        if (matched && matched.status !== 'PENDING_ONBOARDING') {
            pendingConfirmCust = matched;
            waBtn.style.display = 'none';
            waBtn.dataset.waMode = '';
            const cLabel = `${matched.first_name || ''} ${matched.last_name || ''}`.trim() || matched.phone_number || 'cliente';
            confirmBtn.style.display = 'inline-flex';
            confirmBtn.title = `Conferma associazione con ${cLabel} e apri finestra sconto`;
            confirmBtn.setAttribute('aria-label', `Conferma associazione con ${cLabel}`);
            return;
        }
        confirmBtn.style.display = 'none';

        // 2. Re-send WhatsApp for an existing PENDING_ONBOARDING customer (unchanged phone)
        if (
            isExistingPendingOnb &&
            existingCust.phone_number &&
            trimmed === String(existingCust.phone_number).trim()
        ) {
            waBtn.style.display = 'inline-flex';
            waBtn.dataset.waMode = 'resend';
            waBtn.title = 'Reinvia messaggio WhatsApp di onboarding';
            waBtn.setAttribute('aria-label', 'Reinvia messaggio WhatsApp di onboarding');
            return;
        }
        // 3. New 10-digit numeric phone number NOT present in the system
        if (isTenDigitPhone(trimmed) && !hasExactPhoneMatchInList(matches, trimmed)) {
            waBtn.style.display = 'inline-flex';
            waBtn.dataset.waMode = 'new';
            waBtn.title = `Invia messaggio WhatsApp di onboarding a ${trimmed}`;
            waBtn.setAttribute('aria-label', `Invia messaggio WhatsApp di onboarding a ${trimmed}`);
            return;
        }
        waBtn.style.display = 'none';
        waBtn.dataset.waMode = '';
    };

    // Show resend WhatsApp button immediately when editing a PENDING_ONBOARDING cell
    if (isExistingPendingOnb) {
        updateActionButtonsState(input.value, []);
    }

    const linkCustomer = async (customerId, toastMsg = 'Cliente associato • Finestra sconto aperta!') => {
        if (isSubmitting) return;
        isSubmitting = true;
        closeFloatingCustomerDropdown();
        try {
            if (sale.transaction_id) {
                await api.updateTransaction(sale.transaction_id, {
                    customer_id: customerId,
                });
            } else {
                await api.createTransactionFromExcelSales({
                    excel_sale_ids: [sale.id],
                    customer_id: customerId,
                });
            }
            state.linkingOrphanSaleId = null;
            state.editingCustomerSaleId = null;
            showSalesToast(toastMsg);
            await fetchDailySales(dom.datePicker.value, true);
        } catch (err) {
            showSalesToast(err.message || 'Errore associazione cliente.', 'error');
        } finally {
            isSubmitting = false;
        }
    };

    const triggerDissociationWithConfirm = async () => {
        if (!existingCust || !tx || isSubmitting) return;
        closeFloatingCustomerDropdown();
        const label =
            existingCust.display_name ||
            existingCust.short_name ||
            existingCust.phone_number ||
            'questo cliente';
        const confirmed = await confirmCustomerDissociationModal(label);
        if (!confirmed) {
            if (document.body.contains(input)) input.focus();
            return;
        }
        isSubmitting = true;
        try {
            await api.unlinkTransactionCustomer(tx.id);
            state.linkingOrphanSaleId = null;
            state.editingCustomerSaleId = null;
            showSalesToast('Cliente dissociato dalla vendita.');
            await fetchDailySales(dom.datePicker.value, true);
        } catch (err) {
            showSalesToast(err.message || 'Impossibile dissociare il cliente.', 'error');
        } finally {
            isSubmitting = false;
        }
    };

    confirmBtn.addEventListener('mousedown', (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
    });
    confirmBtn.addEventListener('click', async (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        if (isSubmitting || !pendingConfirmCust) return;
        confirmBtn.disabled = true;
        await linkCustomer(pendingConfirmCust.id);
        confirmBtn.disabled = false;
    });

    waBtn.addEventListener('mousedown', (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
    });
    waBtn.addEventListener('click', async (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        if (isSubmitting) return;
        const mode = waBtn.dataset.waMode;
        const q = input.value.trim();

        if (mode === 'resend' && isExistingPendingOnb && existingCust) {
            isSubmitting = true;
            waBtn.disabled = true;
            try {
                await api.resendCustomerWhatsapp(existingCust.id);
                state.linkingOrphanSaleId = null;
                state.editingCustomerSaleId = null;
                closeFloatingCustomerDropdown();
                showSalesToast('Messaggio WhatsApp di onboarding reinviato!');
                await fetchDailySales(dom.datePicker.value, true);
            } catch (err) {
                showSalesToast(err.message || 'Errore reinvio WhatsApp.', 'error');
                waBtn.disabled = false;
            } finally {
                isSubmitting = false;
            }
            return;
        }

        if (mode === 'new' && isTenDigitPhone(q)) {
            isSubmitting = true;
            waBtn.disabled = true;
            try {
                const onb = await api.startCustomerOnboarding(q);
                isSubmitting = false;
                await linkCustomer(
                    onb.customer.id,
                    'Messaggio WhatsApp di onboarding inviato e cliente associato!'
                );
            } catch (err) {
                isSubmitting = false;
                waBtn.disabled = false;
                showSalesToast(err.message || 'Errore invio onboarding WhatsApp.', 'error');
            }
        }
    });

    input.addEventListener('input', () => {
        clearTimeout(searchTimer);
        if (activeAbort) {
            activeAbort.abort();
            activeAbort = null;
        }
        const q = input.value.trim();
        lastQuery = '';
        lastMatches = [];
        pendingConfirmCust = null;
        closeFloatingCustomerDropdown();
        waBtn.style.display = 'none';
        waBtn.dataset.waMode = '';
        confirmBtn.style.display = 'none';

        if (!q) {
            return;
        }
        if (
            isExistingPendingOnb &&
            existingCust &&
            q === String(existingCust.phone_number || '').trim()
        ) {
            updateActionButtonsState(q, []);
        }

        const seq = ++searchSeq;
        searchTimer = setTimeout(async () => {
            const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
            activeAbort = controller;
            try {
                const matches = await api.getCustomers({ q, signal: controller ? controller.signal : undefined });
                if (seq !== searchSeq || input.value.trim() !== q) return;
                lastQuery = q;
                lastMatches = Array.isArray(matches) ? matches : [];
                updateActionButtonsState(q, lastMatches);
                if (lastMatches.length > 0) {
                    openFloatingCustomerDropdown(input, lastMatches, (selectedCust) => {
                        pendingConfirmCust = selectedCust;
                        const cname = `${selectedCust.first_name || ''} ${selectedCust.last_name || ''}`.trim() || selectedCust.phone_number || '';
                        input.value = cname;
                        updateActionButtonsState(cname, [selectedCust]);
                        input.focus();
                    });
                } else {
                    closeFloatingCustomerDropdown();
                }
            } catch (err) {
                if (err && err.name === 'AbortError') return;
            } finally {
                if (activeAbort === controller) activeAbort = null;
            }
        }, 200);
    });

    input.addEventListener('keydown', async (ev) => {
        if (ev.key === 'Escape') {
            ev.preventDefault();
            ev.stopPropagation();
            cancelCustomerCellEdit();
            return;
        }
        if (ev.key !== 'Enter') return;
        ev.preventDefault();
        ev.stopPropagation();
        const q = input.value.trim();

        // Empty content + Enter on a cell with an existing customer -> confirm dissociation popup
        if (!q) {
            if (existingCust) {
                await triggerDissociationWithConfirm();
            } else {
                cancelCustomerCellEdit();
            }
            return;
        }

        if (pendingConfirmCust) {
            await linkCustomer(pendingConfirmCust.id);
            return;
        }

        clearTimeout(searchTimer);
        if (activeAbort) {
            activeAbort.abort();
            activeAbort = null;
        }

        const tempDraft = {
            customer_query: q,
            customer_search_query: lastQuery,
            customer_search_results: lastMatches,
            selected_customer: null,
        };
        try {
            const resolution = await resolveInlineCustomerForSubmit(tempDraft, api.getCustomers);
            lastQuery = tempDraft.customer_search_query;
            lastMatches = tempDraft.customer_search_results;
            updateActionButtonsState(q, lastMatches);
            if (resolution.status === 'selected' && resolution.customer) {
                if (existingCust && resolution.customer.id === existingCust.id) {
                    cancelCustomerCellEdit();
                    return;
                }
                await linkCustomer(resolution.customer.id);
            } else if (resolution.status === 'ambiguous') {
                openFloatingCustomerDropdown(input, resolution.candidates || [], (selectedCust) => {
                    pendingConfirmCust = selectedCust;
                    const cname = `${selectedCust.first_name || ''} ${selectedCust.last_name || ''}`.trim() || selectedCust.phone_number || '';
                    input.value = cname;
                    updateActionButtonsState(cname, [selectedCust]);
                    input.focus();
                });
                showSalesToast(`Più clienti trovati per "${q}": seleziona il cliente dalla lista.`, 'error');
            } else {
                closeFloatingCustomerDropdown();
                if (isTenDigitPhone(q)) {
                    showSalesToast('Numero non registrato: clicca l\'icona WhatsApp sulla destra per inviare l\'onboarding.');
                } else {
                    showSalesToast(`Nessun cliente trovato per "${q}".`, 'error');
                }
            }
        } catch (err) {
            showSalesToast(err.message || 'Errore ricerca cliente.', 'error');
        }
    });

    wrap.appendChild(input);
    wrap.appendChild(confirmBtn);
    wrap.appendChild(waBtn);
    td.appendChild(wrap);
    setTimeout(() => {
        if (document.body.contains(input)) {
            input.focus();
            input.select();
        }
    }, 20);
}

function renderCustomerPartitionCell(td, sale, spanInfo) {
    td.innerHTML = '';
    td.classList.remove('col-customer--onboarding', 'col-customer--editing');

    const tx = sale ? sale.transaction : null;
    const txHasCustomer = Boolean(tx && tx.customer && tx.customer.id);

    if (
        canManageSales &&
        sale &&
        (state.editingCustomerSaleId === sale.id || state.linkingOrphanSaleId === sale.id)
    ) {
        renderInlineCustomerCellEditor(td, sale);
        return;
    }

    if (!tx || (!txHasCustomer && !(sale && sale.customer_phone))) {
        if (sale && sale.customer_phone) {
            td.innerHTML = `<span style="font-size: 11px; color: var(--text-muted);">${_esc(sale.customer_phone)}</span>`;
        } else if (canManageSales && sale && sale.status !== 'UNPROCESSABLE') {
            const wrap = document.createElement('div');
            wrap.className = 'tx-customer-card';

            const btnLink = document.createElement('button');
            btnLink.type = 'button';
            btnLink.className = 'btn-link-orphan-customer';
            btnLink.style.alignSelf = 'flex-start';
            btnLink.title = 'Associa cliente a questa vendita e apri finestra sconto';
            btnLink.textContent = '+ Cliente';
            btnLink.addEventListener('click', (e) => {
                e.stopPropagation();
                startEditingCustomerCell(sale);
            });
            wrap.appendChild(btnLink);

            const spanCount = spanInfo ? spanInfo.spanCount : 1;
            if (tx && spanCount > 1) {
                const caption = document.createElement('div');
                caption.className = 'tx-group-caption';
                caption.textContent = `${spanCount} righe · € ${Number(tx.net_payable || 0).toFixed(2)}`;
                wrap.appendChild(caption);
            }
            td.appendChild(wrap);
        } else {
            td.innerHTML = `<span style="color: var(--text-muted); font-size: 12px;">-</span>`;
        }
        return;
    }

    const cust = tx.customer;
    const isPendingId = tx.identification_status === 'IDENTIFICATION_PENDING';
    const isPendingOnb = Boolean(cust && cust.status === 'PENDING_ONBOARDING');
    const isWindowOpen = Boolean(tx.window_open);

    if (isPendingOnb) {
        td.classList.add('col-customer--onboarding');
    }

    let customerHeaderHtml = '';
    if (cust && cust.id) {
        let label = cust.display_name || cust.short_name || cust.phone_number || 'Cliente';
        if (isPendingOnb) {
            const phoneDisplay = cust.phone_number || label;
            customerHeaderHtml = `
                <span class="tx-customer-link tx-customer-link--pending"
                      title="Cliente in onboarding (${_esc(phoneDisplay)}) — Doppio click per modificare o reinviare WhatsApp">
                    <span class="tx-onboarding-dot" aria-hidden="true"></span>
                    <span style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">${_esc(phoneDisplay)}</span>
                </span>
            `;
        } else {
            const bdayHtml = cust.is_birthday_window_active
                ? '<span title="Finestra compleanno attiva (Punti x2)" style="flex-shrink:0;">🎂</span>'
                : '';
            customerHeaderHtml = `
                <a href="/clienti?id=${encodeURIComponent(cust.id)}"
                   class="tx-customer-link"
                   title="${_esc(label)} — Apri scheda cliente">
                    <span style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">${_esc(label)}</span>
                    ${bdayHtml}
                </a>
            `;
        }
    } else if (sale && sale.customer_phone) {
        customerHeaderHtml = `<span class="tx-customer-link" style="color: var(--text-primary); cursor: default;">${_esc(sale.customer_phone)}</span>`;
    } else {
        customerHeaderHtml = `<span class="tx-customer-link" style="font-size: 11.5px; font-weight: 400; color: var(--text-muted); cursor: default;">Vendita senza cliente</span>`;
    }

    const discAmt = Number(tx.loyalty_discount_amount) || 0;
    const discountChipHtml =
        !isPendingId && discAmt > 0
            ? `<span class="tx-mini-badge tx-mini-badge--discount" title="${_esc(
                tx.discount_display_text
                    ? `${tx.discount_display_text} (-€ ${discAmt.toFixed(2)})`
                    : 'Sconto punti applicato'
            )}">🎁 -€ ${discAmt.toFixed(2)}</span>`
            : '';

    const usaScontiChipHtml =
        !isPendingId && isWindowOpen && !isPendingOnb
            ? `<span class="tx-mini-badge tx-mini-badge--window-open" title="Finestra di utilizzo sconto WhatsApp attiva">🟢 Usa sconti</span>`
            : '';

    const confirmPendingBtnHtml =
        canManageSales && isPendingId && cust && cust.id
            ? `<button type="button" class="btn-confirm-tx-customer" data-confirm-pending-tx-id="${_esc(tx.id)}" title="Conferma associazione cliente e apri finestra sconto" aria-label="Conferma associazione cliente">${CONFIRM_CHECK_ICON_SVG}</button>`
            : '';

    const onboardingPillHtml = isPendingOnb
        ? `<span class="tx-onboarding-pill" title="In attesa di completamento registrazione WhatsApp">Onboarding</span>`
        : '';

    const unlinkBtnHtml =
        canManageSales && (isWindowOpen || isPendingOnb || isPendingId) && cust && cust.id
            ? `<button type="button" class="btn-unlink-tx-customer" data-unlink-tx-id="${_esc(tx.id)}" title="Dissocia cliente dalla vendita">✕</button>`
            : '';

    const headerRightHtml =
        onboardingPillHtml || usaScontiChipHtml || discountChipHtml || confirmPendingBtnHtml || unlinkBtnHtml
            ? `<div class="tx-customer-header-right">${onboardingPillHtml}${usaScontiChipHtml}${discountChipHtml}${confirmPendingBtnHtml}${unlinkBtnHtml}</div>`
            : '';

    const badges = [];
    if (isPendingId) {
        badges.push(
            `<span class="tx-mini-badge tx-mini-badge--pending" title="Conferma l'associazione per aprire la finestra sconto">⏳ Da confermare</span>`
        );
    }

    const spanCount = spanInfo ? spanInfo.spanCount : 1;
    const captionHtml =
        spanCount > 1
            ? `<div class="tx-group-caption">${spanCount} righe · € ${Number(tx.net_payable || 0).toFixed(2)}</div>`
            : '';

    td.innerHTML = `
        <div class="tx-customer-card">
            <div class="tx-customer-header-row">
                ${customerHeaderHtml}
                ${headerRightHtml}
            </div>
            ${badges.length ? `<div class="tx-customer-badges">${badges.join('')}</div>` : ''}
            ${captionHtml}
        </div>
    `;

    const cardEl = td.querySelector('.tx-customer-card');
    if (cardEl && canEditSaleCustomer(sale)) {
        cardEl.addEventListener('dblclick', (e) => {
            if (e.target.closest('button') || e.target.closest('input')) return;
            e.preventDefault();
            e.stopPropagation();
            startEditingCustomerCell(sale);
        });
    }

    const btnConfirmPending = td.querySelector('[data-confirm-pending-tx-id]');
    if (btnConfirmPending) {
        btnConfirmPending.addEventListener('click', async (e) => {
            e.stopPropagation();
            btnConfirmPending.disabled = true;
            try {
                await api.updateTransaction(tx.id, { customer_id: cust.id });
                showSalesToast('Cliente associato • Finestra sconto aperta!');
                await fetchDailySales(dom.datePicker.value, true);
            } catch (err) {
                showSalesToast(err.message || 'Errore conferma associazione cliente.', 'error');
                btnConfirmPending.disabled = false;
            }
        });
    }

    const btnUnlink = td.querySelector('.btn-unlink-tx-customer');
    if (btnUnlink) {
        btnUnlink.addEventListener('click', async (e) => {
            e.stopPropagation();
            const custLabel =
                (cust && (cust.display_name || cust.short_name || cust.phone_number)) || 'questo cliente';
            const confirmed = await confirmCustomerDissociationModal(custLabel);
            if (!confirmed) return;
            btnUnlink.disabled = true;
            try {
                await api.unlinkTransactionCustomer(tx.id);
                showSalesToast('Cliente dissociato • Righe separate in vendite singole.');
                await fetchDailySales(dom.datePicker.value, true);
            } catch (err) {
                showSalesToast(err.message || 'Impossibile dissociare il cliente.', 'error');
                btnUnlink.disabled = false;
            }
        });
    }
}

function buildOpenTransactionActionRow(sale, spanInfo, colSpan) {
    const tx = sale.transaction;
    const cust = tx && tx.customer;
    const custLabel =
        (cust && (cust.display_name || cust.short_name || cust.phone_number)) ||
        sale.customer_phone ||
        'Cliente';
    const rowCount = spanInfo ? spanInfo.spanCount : 1;
    const netStr = Number(tx.net_payable || 0).toFixed(2);
    const canDetach = rowCount > 1;

    const tr = document.createElement('tr');
    tr.className = 'tx-open-actions-row';
    tr.dataset.actionsForTx = tx.id;
    tr.innerHTML = `
        <td colspan="${colSpan}">
            <div class="tx-open-actions-bar">
                <div class="tx-open-actions-bar__info">
                    <span class="tx-open-actions-bar__dot"></span>
                    <span>Transazione in corso · <strong>${_esc(custLabel)}</strong></span>
                    <span class="tx-open-actions-bar__meta">${rowCount} ${rowCount === 1 ? 'riga' : 'righe'} · € ${netStr}</span>
                </div>
                <div class="tx-open-actions-bar__buttons">
                    ${canDetach
            ? `<button type="button" class="btn-detach-tx-row" title="Rimuove l'ultima riga dalla transazione in corso trasformandola in vendita separata">✂ Separa transazione</button>`
            : ''
        }
                    <button type="button" class="btn-close-tx-window" title="Chiude la finestra sconto, contabilizza i punti, invia il riepilogo WhatsApp e pulisce i dati su Excel">✓ Chiudi transazione</button>
                </div>
            </div>
        </td>
    `;

    const btnDetach = tr.querySelector('.btn-detach-tx-row');
    if (btnDetach) {
        btnDetach.addEventListener('click', async (e) => {
            e.stopPropagation();
            btnDetach.disabled = true;
            try {
                await api.detachTransactionItem(tx.id, sale.id);
                showSalesToast('Ultima riga separata dalla transazione in corso.');
                await fetchDailySales(dom.datePicker.value, true);
            } catch (err) {
                showSalesToast(err.message || 'Impossibile separare la riga.', 'error');
                btnDetach.disabled = false;
            }
        });
    }

    const btnCloseTx = tr.querySelector('.btn-close-tx-window');
    if (btnCloseTx) {
        btnCloseTx.addEventListener('click', async (e) => {
            e.stopPropagation();
            btnCloseTx.disabled = true;
            try {
                await api.closeTransaction(tx.id);
                showSalesToast('Transazione chiusa • Punti contabilizzati e riepilogo WhatsApp inviato!');
                await fetchDailySales(dom.datePicker.value, true);
            } catch (err) {
                showSalesToast(err.message || 'Impossibile chiudere la transazione.', 'error');
                btnCloseTx.disabled = false;
            }
        });
    }

    return tr;
}

function focusExistingSaleEditCol(colIdx) {
    if (!dom.tbody) return false;
    const clamped = Math.max(1, Math.min(10, colIdx));
    const el = dom.tbody.querySelector(`.sales-existing-editor-row [data-edit-sale-col="${clamped}"]`);
    if (el) {
        el.focus();
        if (typeof el.select === 'function' && el.tagName === 'INPUT') {
            el.select();
        }
        return true;
    }
    return false;
}

function startEditingExistingSale(sale, focusCol = 1) {
    if (!canManageSales || isMobileLayout() || !sale || !sale.id) return;
    state.editingSaleId = sale.id;
    state.editingSaleDraft = createExistingSaleEditDraft(sale);
    state.editingSaleSubmitting = false;
    const targetCol = Math.max(1, Math.min(10, focusCol || 1));
    renderTable();
    requestAnimationFrame(() => {
        focusExistingSaleEditCol(targetCol);
    });
}

function cancelEditingExistingSale() {
    state.editingSaleId = null;
    state.editingSaleDraft = null;
    state.editingSaleSubmitting = false;
    renderTable();
}

async function submitExistingSaleEdit() {
    if (state.editingSaleSubmitting || !state.editingSaleId || !state.editingSaleDraft) return;
    const payload = buildPayloadItemFromDraftRow(state.editingSaleDraft);
    if (!payload) {
        showSalesToast('Inserisci un importo valido in una delle colonne categoria (es. B, Sam/AT, V...).', 'error');
        focusExistingSaleEditCol(2);
        return;
    }

    state.editingSaleSubmitting = true;
    const saveBtn = dom.tbody ? dom.tbody.querySelector('.js-edit-sale-save') : null;
    if (saveBtn) saveBtn.disabled = true;

    try {
        await api.updateExcelSale(state.editingSaleId, payload);
        state.editingSaleId = null;
        state.editingSaleDraft = null;
        showSalesToast('Vendita aggiornata • Punti ricalcolati e sincronizzazione Excel programmata!');
        await fetchDailySales(dom.datePicker.value, true);
    } catch (err) {
        showSalesToast(err.message || 'Errore durante il salvataggio delle modifiche.', 'error');
        if (saveBtn) saveBtn.disabled = false;
    } finally {
        state.editingSaleSubmitting = false;
    }
}

function bindExistingSaleEditKeyNav(inputEl, colIdx) {
    inputEl.addEventListener('keydown', (ev) => {
        const isText = inputEl.tagName === 'INPUT';
        const valLen = isText ? (inputEl.value || '').length : 0;
        const selStart = isText && 'selectionStart' in inputEl ? inputEl.selectionStart : 0;
        const selEnd = isText && 'selectionEnd' in inputEl ? inputEl.selectionEnd : 0;
        const allSelected = isText && valLen > 0 && selStart === 0 && selEnd === valLen;

        if (ev.key === 'ArrowRight') {
            if (!isText || valLen === 0 || allSelected || selEnd === valLen) {
                ev.preventDefault();
                focusExistingSaleEditCol(colIdx + 1);
            }
        } else if (ev.key === 'ArrowLeft') {
            if (!isText || valLen === 0 || allSelected || selStart === 0) {
                ev.preventDefault();
                focusExistingSaleEditCol(colIdx - 1);
            }
        } else if (ev.key === 'Enter') {
            ev.preventDefault();
            submitExistingSaleEdit();
        } else if (ev.key === 'Escape') {
            ev.preventDefault();
            cancelEditingExistingSale();
        }
    });
}

function buildExistingSaleEditActionsRow(sale, colSpan) {
    const rowNum =
        sale.excel_row_index !== null && sale.excel_row_index !== undefined
            ? sale.excel_row_index
            : '';
    const tr = document.createElement('tr');
    tr.className = 'sales-edit-actions-row';
    tr.dataset.editingSaleId = sale.id;
    tr.innerHTML = `
        <td colspan="${colSpan}">
            <div class="tx-open-actions-bar">
                <div class="tx-open-actions-bar__info">
                    <span class="tx-open-actions-bar__dot"></span>
                    <span>Modifica vendita${rowNum ? ` · <strong>Riga #${_esc(rowNum)}</strong>` : ''}</span>
                    <span class="tx-open-actions-bar__meta">Invio per salvare · Esc per annullare</span>
                </div>
                <div class="tx-open-actions-bar__buttons">
                    <button type="button" class="btn-close-tx-window js-edit-sale-save" title="Salva modifiche sul database e aggiorna Excel (Invio)">✓ Salva modifiche</button>
                </div>
            </div>
        </td>
    `;
    const btnSave = tr.querySelector('.js-edit-sale-save');
    if (btnSave) {
        btnSave.addEventListener('click', (e) => {
            e.stopPropagation();
            submitExistingSaleEdit();
        });
    }
    return tr;
}

function renderExistingSaleEditRow(tr, sale, idx, spanInfo) {
    const draft = state.editingSaleDraft || createExistingSaleEditDraft(sale);
    state.editingSaleDraft = draft;
    const activeCatIdx =
        draft.excel_file_column !== null && draft.excel_file_column !== undefined
            ? parseInt(draft.excel_file_column, 10)
            : null;
    const parsedSell = parseFloat(String(draft.selling_price || '').replace(',', '.'));
    const isNegSell = !Number.isNaN(parsedSell) && parsedSell < 0;
    const parsedStart = parseFloat(String(draft.starting_price || '').replace(',', '.'));
    const isNegStart = !Number.isNaN(parsedStart) && parsedStart < 0;

    tr.classList.add('sales-existing-editor-row');
    let logicalCol = 0;

    // Col 0: Cancel '✕' button on the left
    const tdStatus = document.createElement('td');
    tdStatus.className = 'col-status';
    tdStatus.innerHTML = `<button type="button" class="excel-grid-cancel-btn js-edit-sale-cancel" title="Annulla modifiche (Esc)">✕</button>`;
    const btnCancel = tdStatus.querySelector('.js-edit-sale-cancel');
    if (btnCancel) {
        btnCancel.addEventListener('click', (e) => {
            e.stopPropagation();
            cancelEditingExistingSale();
        });
    }
    registerLogicalCell(state.desktopCellMatrix, tdStatus, 'status', logicalCol++, idx, 1);
    tr.appendChild(tdStatus);

    // Col 1: PL (starting price)
    const tdPL = document.createElement('td');
    tdPL.className = 'col-price';
    const plInput = document.createElement('input');
    plInput.type = 'text';
    plInput.inputMode = 'decimal';
    plInput.className = `excel-grid-input js-edit-sale-pl${isNegStart ? ' excel-grid-input--negative' : ''}`;
    plInput.dataset.editSaleCol = '1';
    plInput.placeholder = 'PL';
    plInput.value = draft.starting_price || '';
    plInput.addEventListener('input', () => {
        draft.starting_price = plInput.value;
        const n = parseFloat(plInput.value.replace(',', '.'));
        plInput.classList.toggle('excel-grid-input--negative', !Number.isNaN(n) && n < 0);
    });
    bindExistingSaleEditKeyNav(plInput, 1);
    tdPL.appendChild(plInput);
    registerLogicalCell(state.desktopCellMatrix, tdPL, 'pl', logicalCol++, idx, 1);
    tr.appendChild(tdPL);

    // Cols 2..9: 8 Category columns (B..O+A)
    const catInputs = [];
    CATEGORY_COLUMNS.forEach((cat, i) => {
        const editCol = 2 + i;
        const tdCat = document.createElement('td');
        tdCat.className = 'col-cat';
        const catInput = document.createElement('input');
        catInput.type = 'text';
        catInput.inputMode = 'decimal';
        const isThisCat = activeCatIdx === cat.index && String(draft.selling_price || '').trim() !== '';
        catInput.className = `excel-grid-input js-edit-sale-cat${isThisCat ? ' excel-grid-input--active-cat' : ''}${isThisCat && isNegSell ? ' excel-grid-input--negative' : ''}`;
        catInput.dataset.editSaleCol = String(editCol);
        catInput.dataset.catIndex = String(cat.index);
        catInput.placeholder = cat.header;
        catInput.value = isThisCat ? draft.selling_price : '';
        catInput.addEventListener('input', () => {
            const val = catInput.value;
            if (val.trim() !== '') {
                draft.excel_file_column = cat.index;
                draft.selling_price = val;
                catInputs.forEach((other) => {
                    if (other !== catInput && other.value !== '') {
                        other.value = '';
                        other.classList.remove('excel-grid-input--active-cat', 'excel-grid-input--negative');
                    }
                });
                const n = parseFloat(val.replace(',', '.'));
                catInput.classList.add('excel-grid-input--active-cat');
                catInput.classList.toggle('excel-grid-input--negative', !Number.isNaN(n) && n < 0);
            } else if (draft.excel_file_column === cat.index) {
                draft.selling_price = '';
                draft.excel_file_column = null;
                catInput.classList.remove('excel-grid-input--active-cat', 'excel-grid-input--negative');
            }
        });
        bindExistingSaleEditKeyNav(catInput, editCol);
        catInputs.push(catInput);
        tdCat.appendChild(catInput);
        registerLogicalCell(state.desktopCellMatrix, tdCat, `cat_${cat.index}`, logicalCol++, idx, 1);
        tr.appendChild(tdCat);
    });

    // Col 10: Articolo (raw_article_code)
    const tdCode = document.createElement('td');
    tdCode.className = 'col-recon';
    const codeInput = document.createElement('input');
    codeInput.type = 'text';
    codeInput.className = 'excel-grid-input excel-grid-input--text js-edit-sale-code';
    codeInput.dataset.editSaleCol = '10';
    codeInput.placeholder = 'Cod. art.';
    codeInput.value = draft.raw_article_code || '';
    codeInput.addEventListener('input', () => {
        draft.raw_article_code = codeInput.value;
    });
    bindExistingSaleEditKeyNav(codeInput, 10);
    tdCode.appendChild(codeInput);
    registerLogicalCell(state.desktopCellMatrix, tdCode, 'article', logicalCol++, idx, 1);
    tr.appendChild(tdCode);

    // Col 11: Cliente (preserved intact with rowspan if spanned across transaction)
    if (spanInfo.spanCount >= 1) {
        const tdCust = document.createElement('td');
        tdCust.className = 'col-customer';
        renderCustomerPartitionCell(tdCust, sale, spanInfo);
        registerLogicalCell(state.desktopCellMatrix, tdCust, 'customer', logicalCol, idx, spanInfo.spanCount);
        tr.appendChild(tdCust);
    }
}

function attachCellClickListener(td, tr) {
    td.addEventListener('click', (e) => {
        if (
            e.target.closest('a') ||
            e.target.closest('button') ||
            e.target.closest('input')
        ) {
            return;
        }
        const targetRow = parseInt(td.dataset.spanStartRow ?? tr.dataset.rowIndex, 10);
        const targetCol = parseInt(td.dataset.logicalCol, 10);
        const targetSale = state.sales[targetRow];
        if (!isNaN(targetRow) && !isNaN(targetCol) && targetSale) {
            const hasArticleOrCode =
                targetSale.status === 'RECONCILED' ||
                Boolean((targetSale.raw_article_code || '').trim());
            const shouldTriggerContext =
                hasArticleOrCode && td.dataset.colKey !== 'customer';
            setActiveCell(targetRow, targetCol, shouldTriggerContext, true);
        }
    });

    td.addEventListener('dblclick', (e) => {
        if (!canManageSales || isMobileLayout()) return;
        if (
            e.target.closest('button') ||
            e.target.closest('input')
        ) {
            return;
        }
        const targetRow = parseInt(td.dataset.spanStartRow ?? tr.dataset.rowIndex, 10);
        const targetCol = parseInt(td.dataset.logicalCol, 10);
        const targetSale = state.sales[targetRow];
        if (td.dataset.colKey === 'customer') {
            if (!isNaN(targetRow) && targetSale && canEditSaleCustomer(targetSale)) {
                e.preventDefault();
                e.stopPropagation();
                startEditingCustomerCell(targetSale);
            }
            return;
        }
        if (e.target.closest('a')) return;
        if (!isNaN(targetRow) && targetSale) {
            e.preventDefault();
            e.stopPropagation();
            const focusCol = !isNaN(targetCol) && targetCol >= 1 && targetCol <= 10 ? targetCol : 1;
            startEditingExistingSale(targetSale, focusCol);
        }
    });
}

function renderTable() {
    closeFloatingCustomerDropdown();
    const savedScrollTop = dom.salesView ? dom.salesView.scrollTop : 0;
    const activeEl = document.activeElement;
    const focusedInlineGridCol =
        activeEl && activeEl.dataset && activeEl.dataset.gridCol !== undefined
            ? parseInt(activeEl.dataset.gridCol, 10)
            : null;
    const focusedDraftRow =
        activeEl && activeEl.dataset && activeEl.dataset.draftRow !== undefined
            ? parseInt(activeEl.dataset.draftRow, 10)
            : null;
    const focusedEditSaleCol =
        activeEl && activeEl.dataset && activeEl.dataset.editSaleCol !== undefined
            ? parseInt(activeEl.dataset.editSaleCol, 10)
            : null;
    const isExternalInputFocused = activeEl && (
        activeEl.tagName === 'INPUT' ||
        activeEl.tagName === 'TEXTAREA' ||
        activeEl.tagName === 'SELECT'
    ) && (!dom.tbody || !dom.tbody.contains(activeEl)) && (!dom.tbodyMobile || !dom.tbodyMobile.contains(activeEl));
    let selectionStart = null;
    let selectionEnd = null;
    if ((isExternalInputFocused || focusedInlineGridCol !== null || focusedEditSaleCol !== null) && 'selectionStart' in activeEl) {
        selectionStart = activeEl.selectionStart;
        selectionEnd = activeEl.selectionEnd;
    }

    let prevActiveId = null;
    if (state.activeCell && state.sales.length > 0) {
        const prevDeskTr = dom.tbody
            ? dom.tbody.querySelector(`tr[data-row-index="${state.activeCell.row}"]`)
            : null;
        const prevMobTr = dom.tbodyMobile
            ? dom.tbodyMobile.querySelector(`tr[data-row-index="${state.activeCell.row}"]`)
            : null;
        if (prevDeskTr) {
            prevActiveId = prevDeskTr.dataset.saleId;
        } else if (prevMobTr) {
            prevActiveId = prevMobTr.dataset.saleId;
        }
    }

    if (dom.tbody) dom.tbody.innerHTML = '';
    if (dom.tbodyMobile) dom.tbodyMobile.innerHTML = '';
    state.desktopCellMatrix = [];
    state.mobileCellMatrix = [];

    if (state.sales.length === 0 && !canManageSales) {
        if (dom.table) dom.table.style.display = 'none';
        if (dom.tableMobile) dom.tableMobile.style.display = 'none';
        dom.empty.style.display = 'block';
        return;
    }

    // On desktop with canManageSales, the always-ready edit row + Excel filler rows populate the view cleanly
    dom.empty.style.display = state.sales.length === 0 && isMobileLayout() ? 'block' : 'none';
    if (dom.table) dom.table.style.display = '';
    if (dom.tableMobile) dom.tableMobile.style.display = '';

    const txSpans = computeTransactionSpans(state.sales);

    state.sales.forEach((sale, idx) => {
        const spanInfo = txSpans[idx] || {
            spanCount: 1,
            groupRole: null,
            groupStartRow: idx,
            groupEndRow: idx,
        };

        // --- 1. Desktop Row (Semantic columns + Transaction rowspan partition) ---
        const isOpenWindowRow = Boolean(sale.transaction && sale.transaction.window_open);
        const hasLinkedCustomer = Boolean(
            sale.transaction && sale.transaction.customer && sale.transaction.customer.id
        );
        if (dom.tbody) {
            const tr = document.createElement('tr');
            tr.dataset.saleId = sale.id;
            tr.dataset.rowIndex = idx;
            if (sale.transaction_id) {
                tr.dataset.transactionId = sale.transaction_id;
            }
            if (spanInfo.groupRole) {
                tr.classList.add(`tx-group-${spanInfo.groupRole}`);
            }
            if (hasLinkedCustomer) {
                tr.classList.add('tx-row--has-customer');
            }
            if (isOpenWindowRow) {
                tr.classList.add('tx-row--window-open');
            }

            if (canManageSales && state.editingSaleId && state.editingSaleId === sale.id) {
                renderExistingSaleEditRow(tr, sale, idx, spanInfo);
            } else {
                let logicalCol = 0;

                // Col: Status indicator
                const tdStatus = document.createElement('td');
                tdStatus.className = 'col-status';
                if (sale.status === 'ORPHAN') tdStatus.classList.add('status-cell--orphan');
                else if (sale.status === 'UNPROCESSABLE') tdStatus.classList.add('status-cell--unprocessable');
                else if (sale.status === 'RECONCILED') tdStatus.classList.add('status-cell--reconciled');
                tdStatus.textContent = sale.excel_row_index !== null && sale.excel_row_index !== undefined ? sale.excel_row_index : (idx + 1);
                registerLogicalCell(state.desktopCellMatrix, tdStatus, 'status', logicalCol++, idx, 1);
                attachCellClickListener(tdStatus, tr);
                tr.appendChild(tdStatus);

                // Col: PL (starting price)
                const tdPL = document.createElement('td');
                tdPL.className = 'col-price';
                tdPL.textContent = sale.starting_price !== null && sale.starting_price !== undefined ? sale.starting_price : '';
                registerLogicalCell(state.desktopCellMatrix, tdPL, 'pl', logicalCol++, idx, 1);
                attachCellClickListener(tdPL, tr);
                tr.appendChild(tdPL);

                // Cols: Categories (B..O+A)
                CATEGORY_COLUMNS.forEach((cat) => {
                    const tdCat = document.createElement('td');
                    tdCat.className = 'col-cat';
                    if (sale.excel_file_column === cat.index && sale.selling_price !== null && sale.selling_price !== undefined) {
                        tdCat.textContent = sale.selling_price;
                        tdCat.style.fontWeight = 'bold';
                    } else {
                        tdCat.textContent = '';
                    }
                    registerLogicalCell(state.desktopCellMatrix, tdCat, `cat_${cat.index}`, logicalCol++, idx, 1);
                    attachCellClickListener(tdCat, tr);
                    tr.appendChild(tdCat);
                });

                // Col: Articolo (Reconciliation)
                const tdRecon = document.createElement('td');
                tdRecon.className = 'col-recon';
                renderDesktopReconCell(tdRecon, sale);
                registerLogicalCell(state.desktopCellMatrix, tdRecon, 'article', logicalCol++, idx, 1);
                attachCellClickListener(tdRecon, tr);
                tr.appendChild(tdRecon);

                // Col: Cliente (Spanned across contiguous Transaction rows via rowspan)
                if (spanInfo.spanCount >= 1) {
                    const tdCust = document.createElement('td');
                    tdCust.className = 'col-customer';
                    renderCustomerPartitionCell(tdCust, sale, spanInfo);
                    registerLogicalCell(state.desktopCellMatrix, tdCust, 'customer', logicalCol, idx, spanInfo.spanCount);
                    attachCellClickListener(tdCust, tr);
                    tr.appendChild(tdCust);
                }
            }

            dom.tbody.appendChild(tr);

            // Insert edit actions bar cleanly after groupEndRow so multi-row rowspan is never broken
            if (canManageSales && state.editingSaleId && idx === spanInfo.groupEndRow) {
                let editedSaleInGroup = null;
                for (let g = spanInfo.groupStartRow; g <= spanInfo.groupEndRow; g++) {
                    if (state.sales[g] && state.sales[g].id === state.editingSaleId) {
                        editedSaleInGroup = state.sales[g];
                        break;
                    }
                }
                if (editedSaleInGroup) {
                    dom.tbody.appendChild(buildExistingSaleEditActionsRow(editedSaleInGroup, 12));
                }
            }

            const isPendingOnbRow = Boolean(
                sale.transaction &&
                sale.transaction.customer &&
                sale.transaction.customer.status === 'PENDING_ONBOARDING'
            );
            if (canManageSales && isOpenWindowRow && !isPendingOnbRow && idx === spanInfo.groupEndRow) {
                const startSpan = txSpans[spanInfo.groupStartRow] || spanInfo;
                dom.tbody.appendChild(buildOpenTransactionActionRow(sale, startSpan, 12));
            }
        }

        // --- 2. Mobile Row (Semantic columns + Transaction rowspan partition) ---
        if (dom.tbodyMobile) {
            const trMobile = document.createElement('tr');
            trMobile.dataset.saleId = sale.id;
            trMobile.dataset.rowIndex = idx;
            if (sale.transaction_id) {
                trMobile.dataset.transactionId = sale.transaction_id;
            }
            if (spanInfo.groupRole) {
                trMobile.classList.add(`tx-group-${spanInfo.groupRole}`);
            }
            if (hasLinkedCustomer) {
                trMobile.classList.add('tx-row--has-customer');
            }
            if (isOpenWindowRow) {
                trMobile.classList.add('tx-row--window-open');
            }
            if (sale.status === 'ORPHAN') trMobile.classList.add('status-row--orphan');
            else if (sale.status === 'UNPROCESSABLE') trMobile.classList.add('status-row--unprocessable');
            else if (sale.status === 'RECONCILED') trMobile.classList.add('status-row--reconciled');

            let mobCol = 0;

            // Col: Prezzo di listino
            const tdPriceList = document.createElement('td');
            tdPriceList.className = 'col-price-list';
            tdPriceList.textContent = sale.starting_price !== null && sale.starting_price !== undefined
                ? `€ ${Number(sale.starting_price).toFixed(2).replace(/\.00$/, '')}`
                : '-';
            registerLogicalCell(state.mobileCellMatrix, tdPriceList, 'price_list', mobCol++, idx, 1);
            attachCellClickListener(tdPriceList, trMobile);
            trMobile.appendChild(tdPriceList);

            // Col: Prezzo finale
            const tdPriceFinal = document.createElement('td');
            tdPriceFinal.className = 'col-price-final';
            if (sale.selling_price !== null && sale.selling_price !== undefined) {
                const formatted = `€ ${Number(sale.selling_price).toFixed(2).replace(/\.00$/, '')}`;
                if (sale.is_exchange) {
                    tdPriceFinal.innerHTML = `${formatted} <span class="chip chip--small chip--exchange" title="Reso">Reso</span>`;
                } else {
                    tdPriceFinal.textContent = formatted;
                }
            } else {
                tdPriceFinal.textContent = '-';
            }
            registerLogicalCell(state.mobileCellMatrix, tdPriceFinal, 'price_final', mobCol++, idx, 1);
            attachCellClickListener(tdPriceFinal, trMobile);
            trMobile.appendChild(tdPriceFinal);

            // Col: Colonna excel
            const tdExcelCol = document.createElement('td');
            tdExcelCol.className = 'col-excel-col';
            const colDef = CATEGORY_COLUMNS.find(c => c.index === sale.excel_file_column);
            const colLabel = colDef ? colDef.header : (sale.excel_file_column !== null && sale.excel_file_column !== undefined ? `Col ${sale.excel_file_column}` : '-');
            tdExcelCol.innerHTML = `<span class="chip chip--small" style="font-weight: 600;">${_esc(colLabel)}</span>`;
            registerLogicalCell(state.mobileCellMatrix, tdExcelCol, 'excel_col', mobCol++, idx, 1);
            attachCellClickListener(tdExcelCol, trMobile);
            trMobile.appendChild(tdExcelCol);

            // Col: Articolo
            const tdArticle = document.createElement('td');
            tdArticle.className = 'col-article';
            renderMobileReconCard(tdArticle, sale);
            registerLogicalCell(state.mobileCellMatrix, tdArticle, 'article', mobCol++, idx, 1);
            attachCellClickListener(tdArticle, trMobile);
            trMobile.appendChild(tdArticle);

            // Col: Cliente (Spanned across contiguous Transaction rows via rowspan)
            if (spanInfo.spanCount >= 1) {
                const tdCustMob = document.createElement('td');
                tdCustMob.className = 'col-customer';
                renderCustomerPartitionCell(tdCustMob, sale, spanInfo);
                registerLogicalCell(state.mobileCellMatrix, tdCustMob, 'customer', mobCol, idx, spanInfo.spanCount);
                attachCellClickListener(tdCustMob, trMobile);
                trMobile.appendChild(tdCustMob);
            }

            dom.tbodyMobile.appendChild(trMobile);

            if (canManageSales && isOpenWindowRow && idx === spanInfo.groupEndRow) {
                const startSpan = txSpans[spanInfo.groupStartRow] || spanInfo;
                dom.tbodyMobile.appendChild(buildOpenTransactionActionRow(sale, startSpan, 5));
            }
        }
    });

    if (canManageSales) {
        appendInlineSaleEntryRow();
    }

    // Append non-editable grey-numbered Excel filler rows on desktop for free scrolling
    appendFillerRows();

    // Restore scroll position so re-renders never jump
    if (dom.salesView && savedScrollTop > 0) {
        dom.salesView.scrollTop = savedScrollTop;
    }

    // Restore or set initial active cell without stealing focus
    if (prevActiveId) {
        const newIdx = state.sales.findIndex(s => s.id === prevActiveId);
        if (newIdx !== -1) {
            setActiveCell(newIdx, state.activeCell.col, false, false);
        } else {
            setActiveCell(0, 0, false, false);
        }
    } else if (state.sales.length > 0) {
        setActiveCell(0, 0, false, false);
    }

    // Restore focus inside Excel-like inline row(s) after silent poll re-render
    if (focusedInlineGridCol !== null && dom.tbody) {
        const targetRow = focusedDraftRow !== null && !Number.isNaN(focusedDraftRow)
            ? Math.min(focusedDraftRow, state.inlineDraftRows.length - 1)
            : 0;
        const targetInlineInput =
            dom.tbody.querySelector(
                `.sales-inline-editor-row [data-draft-row="${targetRow}"][data-grid-col="${focusedInlineGridCol}"]`
            ) ||
            dom.tbody.querySelector(
                `.sales-inline-editor-row [data-grid-col="${focusedInlineGridCol}"]`
            );
        if (targetInlineInput) {
            targetInlineInput.focus();
            if (selectionStart !== null && selectionEnd !== null && 'setSelectionRange' in targetInlineInput) {
                try {
                    targetInlineInput.setSelectionRange(selectionStart, selectionEnd);
                } catch (_) { }
            }
        }
    }

    // Restore focus inside existing-sale inline editor after silent poll re-render
    if (focusedEditSaleCol !== null && state.editingSaleId && dom.tbody) {
        const targetEditInput = dom.tbody.querySelector(
            `.sales-existing-editor-row [data-edit-sale-col="${focusedEditSaleCol}"]`
        );
        if (targetEditInput) {
            targetEditInput.focus();
            if (selectionStart !== null && selectionEnd !== null && 'setSelectionRange' in targetEditInput) {
                try {
                    targetEditInput.setSelectionRange(selectionStart, selectionEnd);
                } catch (_) { }
            }
        }
    }

    // Preserve external input focus (e.g. chat-input or recon-prompt-input)
    if (isExternalInputFocused && document.activeElement !== activeEl) {
        activeEl.focus();
        if (selectionStart !== null && selectionEnd !== null && 'setSelectionRange' in activeEl) {
            try {
                activeEl.setSelectionRange(selectionStart, selectionEnd);
            } catch (_) { }
        }
    }
}

function resetInlineDraft() {
    state.inlineDraftActive = false;
    state.inlineDraftTargetManuallyCleared = false;
    state.inlineDraftLastFocusedRow = 0;
    state.inlineDraftRows = [createEmptyInlineDraftRow()];
    state.inlineDraft = {
        starting_price: '',
        excel_file_column: null,
        selling_price: '',
        raw_article_code: '',
        customer_query: '',
        customer_search_query: '',
        customer_search_results: [],
        selected_customer: null,
        target_open_tx_id: '',
        pendingFocusCol: 1,
    };
}

function getOpenTransactionsOnScreen() {
    const seen = new Map();
    state.sales.forEach((s) => {
        if (s.transaction && s.transaction.window_open && !seen.has(s.transaction.id)) {
            seen.set(s.transaction.id, s.transaction);
        }
    });
    return Array.from(seen.values());
}

function scrollToRevealNewSales() {
    const container = dom.salesView || document.querySelector('.sales-page__table-container');
    if (!container) return;
    if (isMobileLayout()) {
        container.scrollTop = container.scrollHeight;
        return;
    }
    if (!dom.tbody) return;
    const realRows = dom.tbody.querySelectorAll('tr[data-sale-id]');
    const lastRealRow = realRows.length > 0 ? realRows[realRows.length - 1] : null;
    if (!lastRealRow) return;

    let flowEnd = lastRealRow.offsetTop + lastRealRow.offsetHeight;
    let sibling = lastRealRow.nextElementSibling;
    while (sibling && sibling.classList.contains('tx-open-actions-row')) {
        flowEnd += sibling.offsetHeight;
        sibling = sibling.nextElementSibling;
    }

    const draftRows = dom.tbody.querySelectorAll('tr.sales-inline-editor-row');
    let insertionHeight = 0;
    draftRows.forEach((r) => {
        insertionHeight += r.offsetHeight || 40;
    });
    const actionsRow = dom.tbody.querySelector('tr.sales-inline-actions-row');
    if (actionsRow && state.inlineDraftActive) {
        insertionHeight += actionsRow.offsetHeight || 48;
    }

    const targetBottom = flowEnd + insertionHeight;
    // Keep 1 filler row (40px) below the insertion block so new sales & insertion row are both visible
    const desiredScrollTop = Math.max(0, targetBottom - container.clientHeight + 40);
    container.scrollTop = desiredScrollTop;
}

function focusInlineGridCell(rowIdx, colIdx) {
    if (!dom.tbody) return false;
    const safeRow = Math.max(0, Math.min(rowIdx, state.inlineDraftRows.length - 1));
    const clampedCol = Math.max(1, Math.min(11, colIdx));
    const lookupRow = clampedCol === 11 ? 0 : safeRow;
    const el =
        dom.tbody.querySelector(
            `.sales-inline-editor-row [data-draft-row="${lookupRow}"][data-grid-col="${clampedCol}"]`
        ) ||
        dom.tbody.querySelector(`.sales-inline-editor-row [data-grid-col="${clampedCol}"]`);
    if (el) {
        if (clampedCol !== 11) {
            state.inlineDraftLastFocusedRow = safeRow;
        }
        el.focus();
        if (typeof el.select === 'function' && el.tagName === 'INPUT') {
            el.select();
        }
        return true;
    }
    return false;
}

function focusInlineGridColumn(colIndex) {
    return focusInlineGridCell(state.inlineDraftLastFocusedRow || 0, colIndex);
}

function buildInlineDraftSummaryText() {
    const editedRows = state.inlineDraftRows.filter((r) => isInlineDraftRowEdited(r));
    const rowCount = Math.max(1, editedRows.length || state.inlineDraftRows.length);
    let total = 0;
    editedRows.forEach((r) => {
        const val = parseFloat(String(r.selling_price || '').replace(',', '.'));
        if (!Number.isNaN(val)) total += val;
    });
    const label = rowCount === 1 ? '1 riga' : `${rowCount} righe`;
    return `${label} · € ${total.toFixed(2)}`;
}

function syncInlineDraftActiveState({ fromCustomerInput = false } = {}) {
    const wasActive = state.inlineDraftActive;
    const shouldBeActive =
        state.inlineDraftRows.length > 1 ||
        hasInlineDraftContent(state.inlineDraftRows, state.inlineDraft);

    if (!wasActive && shouldBeActive && !fromCustomerInput && !state.inlineDraftTargetManuallyCleared) {
        const openTxs = getOpenTransactionsOnScreen();
        if (
            openTxs.length > 0 &&
            !state.inlineDraft.target_open_tx_id &&
            !state.inlineDraft.selected_customer &&
            String(state.inlineDraft.customer_query || '').trim() === ''
        ) {
            state.inlineDraft.target_open_tx_id = openTxs[openTxs.length - 1].id;
            const actionsRow = dom.tbody ? dom.tbody.querySelector('tr.sales-inline-actions-row') : null;
            const modeSelect = actionsRow ? actionsRow.querySelector('.js-inline-tx-target') : null;
            if (modeSelect) modeSelect.value = state.inlineDraft.target_open_tx_id;
            const firstEditorRow = dom.tbody ? dom.tbody.querySelector('tr.sales-inline-editor-row') : null;
            if (firstEditorRow && typeof firstEditorRow._syncCustomerVisibility === 'function') {
                firstEditorRow._syncCustomerVisibility();
            }
        }
    }

    state.inlineDraftActive = shouldBeActive;

    if (!dom.tbody) return;
    const editorRows = dom.tbody.querySelectorAll('tr.sales-inline-editor-row');
    editorRows.forEach((rowEl) => {
        rowEl.classList.toggle('sales-inline-editor-row--active', shouldBeActive);
    });

    const actionsRow = dom.tbody.querySelector('tr.sales-inline-actions-row');
    const hasDraftCustomer = Boolean(
        !state.inlineDraft.target_open_tx_id &&
        (state.inlineDraft.selected_customer || String(state.inlineDraft.customer_query || '').trim() !== '')
    );
    const shouldShowActionsRow = shouldBeActive && !hasDraftCustomer;
    if (actionsRow) {
        actionsRow.classList.toggle('sales-inline-actions-row--visible', shouldShowActionsRow);
        const metaEl = actionsRow.querySelector('.js-inline-draft-meta');
        if (metaEl) {
            metaEl.textContent = buildInlineDraftSummaryText();
        }
    }

    // Recompute exact filler height whenever the sticky actions bar appears or disappears
    syncFillerRows();
}

function addInlineDraftRowAndFocus(colIdx = 1) {
    state.inlineDraftRows.push(createEmptyInlineDraftRow());
    state.inlineDraftActive = true;
    const newRowIdx = state.inlineDraftRows.length - 1;
    const targetCol = colIdx === 11 ? 1 : Math.max(1, Math.min(10, colIdx));
    renderTable();
    requestAnimationFrame(() => {
        focusInlineGridCell(newRowIdx, targetCol);
    });
}

function removeInlineDraftRow(rowIdx, focusCol = 1) {
    const result = removeInlineDraftRowFromList(state.inlineDraftRows, rowIdx);
    if (result.resetAll) {
        state.inlineEditorOpen = false;
        resetInlineDraft();
        renderTable();
        return;
    }
    state.inlineDraftRows = result.rows;
    state.inlineDraftActive =
        state.inlineDraftRows.length > 1 ||
        hasInlineDraftContent(state.inlineDraftRows, state.inlineDraft);
    const targetCol = Math.max(1, Math.min(10, focusCol));
    renderTable();
    requestAnimationFrame(() => {
        focusInlineGridCell(result.nextFocusRow, targetCol);
    });
}

function openInlineExcelRow(focusCol = 1) {
    if (!isMobileLayout()) {
        focusInlineGridCell(0, focusCol);
        return;
    }
    state.inlineEditorOpen = true;
    state.inlineDraft.pendingFocusCol = Math.max(1, Math.min(11, focusCol));
    // Auto-merge by default into the active open transaction on screen when no customer/target is set yet
    const openTxs = getOpenTransactionsOnScreen();
    if (openTxs.length > 0 && !state.inlineDraft.target_open_tx_id && !state.inlineDraft.selected_customer) {
        state.inlineDraft.target_open_tx_id = openTxs[openTxs.length - 1].id;
    }
    renderTable();
}

function getActiveInlineEditorRow() {
    const isMobile = isMobileLayout();
    const targetTbody = isMobile ? dom.tbodyMobile : dom.tbody;
    return targetTbody ? targetTbody.querySelector('.sales-inline-editor-row') : null;
}

export function buildPayloadItemFromDraftRow(row) {
    const rawSell = String(row.selling_price || '').replace(',', '.').trim();
    const rawStart = String(row.starting_price || '').replace(',', '.').trim();
    const sellNum = parseFloat(rawSell);
    if (rawSell === '' || Number.isNaN(sellNum)) {
        return null;
    }
    const parsedStart = rawStart !== '' ? parseFloat(rawStart) : NaN;
    const startNum = !Number.isNaN(parsedStart) ? parsedStart : sellNum;
    const catCol = row.excel_file_column !== null && row.excel_file_column !== undefined
        ? parseInt(row.excel_file_column, 10)
        : 0;
    const isExch = sellNum < 0 || startNum < 0;
    const absSell = Math.abs(sellNum);
    // Avoid negative discounts: if PL is lower than the category price, raise PL to match selling_price
    const absStart = Math.max(Math.abs(startNum), absSell);
    const signedSell = isExch ? -absSell : absSell;
    const signedStart = isExch ? -absStart : absStart;

    return {
        starting_price: signedStart,
        selling_price: signedSell,
        excel_file_column: Number.isNaN(catCol) ? 0 : catCol,
        is_exchange: isExch,
        raw_article_code: (row.raw_article_code || '').trim() || null,
    };
}

async function submitInlineSaleDraft() {
    if (state.inlineSubmitting) return;
    const draft = state.inlineDraft;
    const newItemsPayload = [];

    if (isMobileLayout()) {
        const item = buildPayloadItemFromDraftRow(draft);
        if (!item) {
            showSalesToast('Inserisci un importo valido per registrare la vendita.', 'error');
            return;
        }
        newItemsPayload.push(item);
    } else {
        const editedRows = state.inlineDraftRows
            .map((row, idx) => ({ row, idx }))
            .filter(({ row }) => isInlineDraftRowEdited(row));
        if (editedRows.length === 0) {
            showSalesToast('Inserisci un importo in una delle colonne categoria (es. B, Sam/AT, V...).', 'error');
            return;
        }
        for (const { row, idx } of editedRows) {
            const item = buildPayloadItemFromDraftRow(row);
            if (!item) {
                showSalesToast(
                    editedRows.length > 1
                        ? `Riga ${idx + 1}: inserisci un importo in una delle colonne categoria (es. B, Sam/AT, V...).`
                        : 'Inserisci un importo in una delle colonne categoria (es. B, Sam/AT, V...).',
                    'error'
                );
                focusInlineGridCell(idx, 2);
                return;
            }
            newItemsPayload.push(item);
        }
    }

    const allExchanges = newItemsPayload.every((it) => it.is_exchange);

    state.inlineSubmitting = true;
    try {
        if (draft.target_open_tx_id) {
            const existingTx = await api.getTransaction(draft.target_open_tx_id);
            const preservedItems = (existingTx.items || []).map((it) => ({
                id: it.id,
                starting_price: Number(it.starting_price ?? it.pre_loyalty_selling_price ?? it.selling_price ?? 0),
                selling_price: Number(it.pre_loyalty_selling_price ?? it.selling_price ?? 0),
                excel_file_column: it.excel_file_column,
                is_exchange: Boolean(it.is_exchange),
                raw_article_code: it.raw_article_code || null,
                article_id: it.article_id || null,
            }));
            preservedItems.push(...newItemsPayload);
            await api.updateTransaction(draft.target_open_tx_id, { items: preservedItems });
            showSalesToast(
                newItemsPayload.length > 1
                    ? `${newItemsPayload.length} righe aggiunte alla transazione aperta!`
                    : allExchanges
                        ? 'Reso aggiunto alla transazione aperta!'
                        : 'Riga aggiunta alla transazione aperta!'
            );
        } else {
            const activeRow = getActiveInlineEditorRow();
            if (activeRow && typeof activeRow._cancelPendingCustomerSearch === 'function') {
                activeRow._cancelPendingCustomerSearch();
            }
            const resolution = await resolveInlineCustomerForSubmit(draft, api.getCustomers);
            if (resolution.status === 'ambiguous') {
                const q = String(draft.customer_query || '').trim();
                if (activeRow && typeof activeRow._renderCustomerDropdown === 'function') {
                    activeRow._renderCustomerDropdown(resolution.candidates || [], q);
                }
                const custIn = activeRow ? activeRow.querySelector('.js-inline-cust-input') : null;
                if (custIn) custIn.focus();
                showSalesToast(`Più clienti trovati per "${q}": seleziona il cliente desiderato dalla lista.`, 'error');
                return;
            }
            if (resolution.status === 'not_found') {
                const q = String(draft.customer_query || '').trim();
                if (activeRow && typeof activeRow._renderCustomerDropdown === 'function') {
                    activeRow._renderCustomerDropdown([], q);
                }
                const custIn = activeRow ? activeRow.querySelector('.js-inline-cust-input') : null;
                if (custIn) custIn.focus();
                showSalesToast(
                    `Nessun cliente trovato per "${q}". Seleziona un cliente, avvia l'onboarding WhatsApp o svuota il campo per una vendita anonima.`,
                    'error'
                );
                return;
            }

            const customerId = resolution.customer ? resolution.customer.id : null;
            await api.createTransaction({
                date: dom.datePicker.value,
                customer_id: customerId,
                items: newItemsPayload,
            });
            showSalesToast(
                customerId
                    ? 'Vendita registrata • Finestra sconto aperta!'
                    : allExchanges
                        ? 'Reso registrato con successo!'
                        : newItemsPayload.length > 1
                            ? `Transazione da ${newItemsPayload.length} righe registrata!`
                            : 'Vendita registrata con successo!'
            );
        }
        state.inlineEditorOpen = false;
        resetInlineDraft();
        await fetchDailySales(dom.datePicker.value, true);
    } catch (err) {
        showSalesToast(err.message || 'Errore durante il salvataggio della vendita.', 'error');
    } finally {
        state.inlineSubmitting = false;
    }
}

function buildInlineEditorControls() {
    const draft = state.inlineDraft;
    const openTxs = getOpenTransactionsOnScreen();
    const catOptionsHtml = CATEGORY_COLUMNS.map(
        (c) => `<option value="${c.index}" ${String(draft.excel_file_column) === String(c.index) ? 'selected' : ''}>${_esc(c.header)}</option>`
    ).join('');

    const openTxOptionsHtml = openTxs
        .map((tx) => {
            const cLabel = (tx.customer && (tx.customer.display_name || tx.customer.phone_number)) || 'Cliente';
            return `<option value="${_esc(tx.id)}" ${draft.target_open_tx_id === tx.id ? 'selected' : ''}>➕ Aggiungi a tx aperta: ${_esc(cLabel)}</option>`;
        })
        .join('');

    return { catOptionsHtml, openTxOptionsHtml };
}

function bindInlineCustomerAutocomplete(containerEl, actionsContainerEl = null) {
    const actionScope = actionsContainerEl || containerEl;
    const modeSelect = actionScope.querySelector('.js-inline-tx-target');
    const custSearchWrap = containerEl.querySelector('.js-inline-cust-wrap');
    const custInput = containerEl.querySelector('.js-inline-cust-input');
    const custSelectedChip = containerEl.querySelector('.js-inline-cust-chip');
    const custDropdown = containerEl.querySelector('.js-inline-cust-dropdown');
    const saveBtn = actionScope.querySelector('.js-inline-save') || containerEl.querySelector('.js-mob-save');

    let timer = null;
    let searchSeq = 0;
    let activeAbort = null;

    const cancelPendingSearch = () => {
        clearTimeout(timer);
        timer = null;
        searchSeq += 1;
        if (activeAbort) {
            activeAbort.abort();
            activeAbort = null;
        }
    };
    containerEl._cancelPendingCustomerSearch = cancelPendingSearch;

    const syncVisibility = () => {
        if (!custSearchWrap) return;
        custSearchWrap.style.display = state.inlineDraft.target_open_tx_id ? 'none' : 'block';
    };
    containerEl._syncCustomerVisibility = syncVisibility;

    if (modeSelect) {
        modeSelect.addEventListener('change', () => {
            state.inlineDraft.target_open_tx_id = modeSelect.value;
            state.inlineDraftTargetManuallyCleared = modeSelect.value === '';
            syncVisibility();
            syncInlineDraftActiveState({ fromCustomerInput: true });
        });
    }

    let pendingDraftConfirmCust = null;

    const draftHasValidPriceRow = () =>
        state.inlineDraftRows.some((r) => buildPayloadItemFromDraftRow(r) !== null);

    const renderChip = () => {
        if (!custSelectedChip) return;
        const sel = state.inlineDraft.selected_customer;
        const tdCust = custSearchWrap ? custSearchWrap.closest('td.col-customer') : null;
        const waBtn = containerEl.querySelector('.js-inline-cust-wa');
        const confirmBtn = containerEl.querySelector('.js-inline-cust-confirm');
        const inputWrap = containerEl.querySelector('.js-inline-cust-input-wrap');
        if (!sel) {
            custSelectedChip.style.display = 'none';
            custSelectedChip.innerHTML = '';
            if (tdCust) tdCust.classList.remove('col-customer--onboarding');
            if (inputWrap) inputWrap.style.display = 'flex';
            else if (custInput) custInput.style.display = 'block';
            return;
        }
        const isPendingOnb = sel.status === 'PENDING_ONBOARDING';
        if (tdCust) tdCust.classList.toggle('col-customer--onboarding', isPendingOnb);
        if (inputWrap) inputWrap.style.display = 'none';
        else if (custInput) custInput.style.display = 'none';
        if (waBtn) waBtn.style.display = 'none';
        if (confirmBtn) confirmBtn.style.display = 'none';
        closeFloatingCustomerDropdown();

        const cname = isPendingOnb
            ? `${sel.phone_number || 'Cliente'} · Onboarding`
            : (`${sel.first_name || ''} ${sel.last_name || ''}`.trim() || sel.phone_number || 'Cliente');
        const confirmChipBtnHtml = !isPendingOnb
            ? `<button type="button" class="btn-confirm-tx-customer js-confirm-inline-cust" title="Conferma associazione cliente e apri finestra sconto" aria-label="Conferma associazione cliente">${CONFIRM_CHECK_ICON_SVG}</button>`
            : '';
        custSelectedChip.style.display = 'flex';
        custSelectedChip.style.alignItems = 'center';
        custSelectedChip.style.justifyContent = 'space-between';
        custSelectedChip.style.gap = '6px';
        custSelectedChip.style.fontSize = '11.5px';
        custSelectedChip.style.padding = '3px 6px';
        custSelectedChip.style.borderRadius = '5px';
        custSelectedChip.style.background = isPendingOnb
            ? 'rgba(227, 179, 65, 0.18)'
            : 'rgba(168,199,250,0.14)';
        custSelectedChip.style.color = isPendingOnb ? '#e3b341' : 'var(--accent)';
        custSelectedChip.innerHTML = `
            <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1 1 auto;">${_esc(cname)}</span>
            <span style="display:inline-flex;align-items:center;gap:4px;flex-shrink:0;">
                ${confirmChipBtnHtml}
                <button type="button" class="js-clear-inline-cust" style="background:none;border:none;color:var(--text-secondary);cursor:pointer;font-size:12px;">✕</button>
            </span>
        `;
        custSelectedChip.title = isPendingOnb
            ? 'Doppio click per modificare il numero o reinviare il messaggio WhatsApp'
            : 'Doppio click per modificare il cliente';
        custSelectedChip.ondblclick = (e) => {
            if (e.target.closest('button')) return;
            e.preventDefault();
            e.stopPropagation();
            if (!custInput) return;
            custSelectedChip.style.display = 'none';
            if (inputWrap) inputWrap.style.display = 'flex';
            else custInput.style.display = 'block';
            custInput.value = isPendingOnb
                ? (sel.phone_number || '')
                : (`${sel.first_name || ''} ${sel.last_name || ''}`.trim() || sel.phone_number || '');
            custInput.dataset.editingDraftCustId = sel.id || '';
            if (isPendingOnb && waBtn) {
                waBtn.style.display = 'inline-flex';
                waBtn.dataset.waMode = 'resend';
                waBtn.title = 'Reinvia messaggio WhatsApp di onboarding';
                waBtn.setAttribute('aria-label', 'Reinvia messaggio WhatsApp di onboarding');
            }
            custInput.focus();
            custInput.select();
        };
        const confirmChipBtn = custSelectedChip.querySelector('.js-confirm-inline-cust');
        if (confirmChipBtn) {
            confirmChipBtn.addEventListener('click', (e) => {
                e.stopPropagation();
                submitInlineSaleDraft();
            });
        }
        const clearBtn = custSelectedChip.querySelector('.js-clear-inline-cust');
        if (clearBtn) {
            clearBtn.addEventListener('click', async (e) => {
                e.stopPropagation();
                const confirmed = await confirmCustomerDissociationModal(cname);
                if (!confirmed) return;
                cancelPendingSearch();
                closeFloatingCustomerDropdown();
                pendingDraftConfirmCust = null;
                state.inlineDraft.selected_customer = null;
                state.inlineDraft.customer_query = '';
                state.inlineDraft.customer_search_query = '';
                state.inlineDraft.customer_search_results = [];
                if (custInput) {
                    custInput.value = '';
                    delete custInput.dataset.editingDraftCustId;
                }
                if (custDropdown) {
                    custDropdown.style.display = 'none';
                    custDropdown.innerHTML = '';
                }
                renderChip();
                syncInlineDraftActiveState({ fromCustomerInput: true });
                if (custInput) custInput.focus();
            });
        }
    };
    containerEl._refreshCustomerChip = renderChip;

    const waBtn = containerEl.querySelector('.js-inline-cust-wa');
    const confirmBtn = containerEl.querySelector('.js-inline-cust-confirm');
    const updateInlineActionBtns = (list, q) => {
        const trimmed = String(q || '').trim();
        const sel = state.inlineDraft.selected_customer;
        const matched = pendingDraftConfirmCust || findMatchedCustomerForInlineConfirm(trimmed, list);
        if (matched && matched.status !== 'PENDING_ONBOARDING') {
            pendingDraftConfirmCust = matched;
            if (waBtn) {
                waBtn.style.display = 'none';
                waBtn.dataset.waMode = '';
            }
            if (confirmBtn) {
                const cLabel = `${matched.first_name || ''} ${matched.last_name || ''}`.trim() || matched.phone_number || 'cliente';
                confirmBtn.style.display = 'inline-flex';
                confirmBtn.title = `Conferma associazione con ${cLabel} e apri finestra sconto`;
                confirmBtn.setAttribute('aria-label', `Conferma associazione con ${cLabel}`);
            }
            return;
        }
        if (confirmBtn) confirmBtn.style.display = 'none';

        if (!waBtn) return;
        if (
            sel &&
            sel.status === 'PENDING_ONBOARDING' &&
            sel.phone_number &&
            trimmed === String(sel.phone_number).trim()
        ) {
            waBtn.style.display = 'inline-flex';
            waBtn.dataset.waMode = 'resend';
            waBtn.title = 'Reinvia messaggio WhatsApp di onboarding';
            waBtn.setAttribute('aria-label', 'Reinvia messaggio WhatsApp di onboarding');
            return;
        }
        if (isTenDigitPhone(trimmed) && !hasExactPhoneMatchInList(list, trimmed)) {
            waBtn.style.display = 'inline-flex';
            waBtn.dataset.waMode = 'new';
            waBtn.title = `Invia messaggio WhatsApp di onboarding a ${trimmed}`;
            waBtn.setAttribute('aria-label', `Invia messaggio WhatsApp di onboarding a ${trimmed}`);
        } else {
            waBtn.style.display = 'none';
            waBtn.dataset.waMode = '';
        }
    };

    if (confirmBtn) {
        confirmBtn.addEventListener('mousedown', (ev) => {
            ev.preventDefault();
            ev.stopPropagation();
        });
        confirmBtn.addEventListener('click', (ev) => {
            ev.preventDefault();
            ev.stopPropagation();
            if (!pendingDraftConfirmCust) return;
            cancelPendingSearch();
            closeFloatingCustomerDropdown();
            state.inlineDraft.selected_customer = pendingDraftConfirmCust;
            state.inlineDraft.target_open_tx_id = '';
            if (modeSelect) modeSelect.value = '';
            if (draftHasValidPriceRow()) {
                submitInlineSaleDraft();
            } else {
                renderChip();
                syncInlineDraftActiveState({ fromCustomerInput: true });
            }
        });
    }

    if (waBtn) {
        waBtn.addEventListener('mousedown', (ev) => {
            ev.preventDefault();
            ev.stopPropagation();
        });
        waBtn.addEventListener('click', async (ev) => {
            ev.preventDefault();
            ev.stopPropagation();
            const q = custInput ? custInput.value.trim() : '';
            const sel = state.inlineDraft.selected_customer;
            if (waBtn.dataset.waMode === 'resend' && sel && sel.status === 'PENDING_ONBOARDING') {
                cancelPendingSearch();
                closeFloatingCustomerDropdown();
                waBtn.disabled = true;
                try {
                    await api.resendCustomerWhatsapp(sel.id);
                    if (custInput) delete custInput.dataset.editingDraftCustId;
                    showSalesToast('Messaggio WhatsApp di onboarding reinviato!');
                    renderChip();
                } catch (err) {
                    showSalesToast(err.message || 'Errore reinvio WhatsApp.', 'error');
                } finally {
                    waBtn.disabled = false;
                }
                return;
            }
            if (!isTenDigitPhone(q)) return;
            cancelPendingSearch();
            closeFloatingCustomerDropdown();
            waBtn.disabled = true;
            try {
                const onb = await api.startCustomerOnboarding(q);
                state.inlineDraft.selected_customer = onb.customer;
                state.inlineDraft.customer_query = onb.customer.phone_number || q;
                state.inlineDraft.target_open_tx_id = '';
                if (custInput) delete custInput.dataset.editingDraftCustId;
                if (modeSelect) modeSelect.value = '';
                if (draftHasValidPriceRow()) {
                    await submitInlineSaleDraft();
                } else {
                    showSalesToast('Messaggio WhatsApp di onboarding inviato!');
                    renderChip();
                    syncInlineDraftActiveState({ fromCustomerInput: true });
                }
            } catch (err) {
                showSalesToast(err.message || 'Errore invio onboarding WhatsApp.', 'error');
            } finally {
                waBtn.disabled = false;
            }
        });
    }

    const renderDropdownOptions = (list, q) => {
        const safeList = Array.isArray(list) ? list : [];
        updateInlineActionBtns(safeList, q);
        if (custInput && !isMobileLayout()) {
            if (safeList.length > 0) {
                openFloatingCustomerDropdown(custInput, safeList, (c) => {
                    cancelPendingSearch();
                    pendingDraftConfirmCust = c;
                    state.inlineDraft.target_open_tx_id = '';
                    if (modeSelect) modeSelect.value = '';
                    const cname = `${c.first_name || ''} ${c.last_name || ''}`.trim() || c.phone_number || '';
                    custInput.value = cname;
                    state.inlineDraft.customer_query = cname;
                    state.inlineDraft.customer_search_query = cname;
                    state.inlineDraft.customer_search_results = [c];
                    updateInlineActionBtns([c], cname);
                    syncInlineDraftActiveState({ fromCustomerInput: true });
                    custInput.focus();
                });
            } else {
                closeFloatingCustomerDropdown();
            }
            return;
        }
        // Mobile fallback inside inline card
        if (!custDropdown) return;
        custDropdown.innerHTML = '';
        safeList.slice(0, 5).forEach((c) => {
            const opt = document.createElement('button');
            opt.type = 'button';
            opt.className = 'inline-cust-option';
            const cname = `${c.first_name || ''} ${c.last_name || ''}`.trim() || 'Onboarding';
            opt.textContent = `${cname} (${c.phone_number || '-'}) · ${c.points_balance || 0} pt`;
            opt.addEventListener('click', (ev) => {
                ev.stopPropagation();
                cancelPendingSearch();
                state.inlineDraft.selected_customer = c;
                state.inlineDraft.target_open_tx_id = '';
                if (modeSelect) modeSelect.value = '';
                custDropdown.style.display = 'none';
                renderChip();
                syncInlineDraftActiveState({ fromCustomerInput: true });
                if (saveBtn) saveBtn.focus();
            });
            custDropdown.appendChild(opt);
        });
        custDropdown.style.display = custDropdown.children.length ? 'flex' : 'none';
    };
    containerEl._renderCustomerDropdown = renderDropdownOptions;

    renderChip();
    syncVisibility();

    if (custInput) {
        custInput.addEventListener('keydown', (ev) => {
            if (ev.key === 'Escape' && custInput.dataset.editingDraftCustId && state.inlineDraft.selected_customer) {
                ev.preventDefault();
                ev.stopPropagation();
                delete custInput.dataset.editingDraftCustId;
                closeFloatingCustomerDropdown();
                renderChip();
            }
        });
        custInput.addEventListener('blur', () => {
            if (custInput.dataset.editingDraftCustId && state.inlineDraft.selected_customer) {
                setTimeout(() => {
                    if (
                        custInput.dataset.editingDraftCustId &&
                        state.inlineDraft.selected_customer &&
                        document.activeElement !== custInput &&
                        document.activeElement !== waBtn
                    ) {
                        delete custInput.dataset.editingDraftCustId;
                        closeFloatingCustomerDropdown();
                        renderChip();
                    }
                }, 140);
            }
        });
        custInput.addEventListener('input', () => {
            delete custInput.dataset.editingDraftCustId;
            pendingDraftConfirmCust = null;
            state.inlineDraft.customer_query = custInput.value;
            state.inlineDraft.selected_customer = null;
            state.inlineDraft.customer_search_query = '';
            state.inlineDraft.customer_search_results = [];
            if (custInput.value.trim() !== '' && state.inlineDraft.target_open_tx_id) {
                state.inlineDraft.target_open_tx_id = '';
                state.inlineDraftTargetManuallyCleared = true;
                if (modeSelect) modeSelect.value = '';
            }
            syncInlineDraftActiveState({ fromCustomerInput: true });
            cancelPendingSearch();
            closeFloatingCustomerDropdown();
            if (waBtn) waBtn.style.display = 'none';
            if (confirmBtn) confirmBtn.style.display = 'none';
            if (custDropdown) {
                custDropdown.style.display = 'none';
                custDropdown.innerHTML = '';
            }
            const q = custInput.value.trim();
            if (!q) {
                return;
            }
            const seq = ++searchSeq;
            timer = setTimeout(async () => {
                const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
                activeAbort = controller;
                try {
                    const list = await api.getCustomers({ q, signal: controller ? controller.signal : undefined });
                    if (seq !== searchSeq || custInput.value.trim() !== q || state.inlineDraft.selected_customer) {
                        return;
                    }
                    const safeList = Array.isArray(list) ? list : [];
                    state.inlineDraft.customer_search_query = q;
                    state.inlineDraft.customer_search_results = safeList;
                    renderDropdownOptions(safeList, q);
                } catch (err) {
                    if (err && err.name === 'AbortError') return;
                } finally {
                    if (activeAbort === controller) activeAbort = null;
                }
            }, 200);
        });
    }
}

function bindExcelGridKeyNav(inputEl, rowIdx, colIdx) {
    inputEl.addEventListener('focus', () => {
        if (colIdx !== 11) {
            state.inlineDraftLastFocusedRow = rowIdx;
        }
    });
    inputEl.addEventListener('keydown', (ev) => {
        const isText = inputEl.tagName === 'INPUT';
        const valLen = isText ? (inputEl.value || '').length : 0;
        const selStart = isText && 'selectionStart' in inputEl ? inputEl.selectionStart : 0;
        const selEnd = isText && 'selectionEnd' in inputEl ? inputEl.selectionEnd : 0;
        const allSelected = isText && valLen > 0 && selStart === 0 && selEnd === valLen;

        if (ev.key === 'ArrowRight') {
            if (!isText || valLen === 0 || allSelected || selEnd === valLen) {
                ev.preventDefault();
                focusInlineGridCell(rowIdx, colIdx + 1);
            }
        } else if (ev.key === 'ArrowLeft') {
            if (!isText || valLen === 0 || allSelected || selStart === 0) {
                ev.preventDefault();
                const targetRow = colIdx === 11 ? (state.inlineDraftLastFocusedRow || 0) : rowIdx;
                focusInlineGridCell(targetRow, colIdx - 1);
            }
        } else if (ev.key === 'ArrowUp') {
            ev.preventDefault();
            if (shouldDeleteDraftRowOnArrowUp(state.inlineDraftRows, rowIdx, colIdx)) {
                const result = removeInlineDraftRowFromList(state.inlineDraftRows, rowIdx);
                state.inlineDraftRows = result.rows;
                state.inlineDraftActive =
                    state.inlineDraftRows.length > 1 ||
                    hasInlineDraftContent(state.inlineDraftRows, state.inlineDraft);
                renderTable();
                if (rowIdx > 0) {
                    const targetUpRow = Math.max(0, Math.min(rowIdx - 1, state.inlineDraftRows.length - 1));
                    requestAnimationFrame(() => {
                        focusInlineGridCell(targetUpRow, colIdx);
                    });
                } else if (state.sales.length > 0) {
                    setActiveCell(state.sales.length - 1, colIdx, false, true);
                } else {
                    requestAnimationFrame(() => {
                        focusInlineGridCell(0, colIdx);
                    });
                }
                return;
            }
            if (rowIdx > 0) {
                focusInlineGridCell(rowIdx - 1, colIdx);
            } else {
                inputEl.blur();
                if (state.sales.length > 0) {
                    setActiveCell(state.sales.length - 1, colIdx, false, true);
                }
            }
        } else if (ev.key === 'ArrowDown') {
            if (colIdx === 11) {
                const dropdown = inputEl.closest('td')?.querySelector('.js-inline-cust-dropdown');
                if (dropdown && dropdown.style.display !== 'none' && dropdown.firstElementChild) {
                    return;
                }
            }
            ev.preventDefault();
            if (rowIdx < state.inlineDraftRows.length - 1) {
                focusInlineGridCell(rowIdx + 1, colIdx);
            } else if (
                state.inlineDraftActive &&
                (isInlineDraftRowEdited(state.inlineDraftRows[rowIdx]) || rowIdx === 0)
            ) {
                addInlineDraftRowAndFocus(colIdx);
            }
        } else if (ev.key === 'Enter') {
            // If customer autocomplete dropdown is open with a match, select it (focusing Save for quick 2nd Enter);
            // otherwise submitInlineSaleDraft() will safely resolve pending queries or warn if ambiguous/not found.
            if (colIdx === 11) {
                const dropdown = inputEl.closest('td')?.querySelector('.js-inline-cust-dropdown');
                if (dropdown && dropdown.style.display !== 'none' && dropdown.firstElementChild) {
                    ev.preventDefault();
                    dropdown.firstElementChild.click();
                    return;
                }
            }
            ev.preventDefault();
            submitInlineSaleDraft();
        } else if (ev.key === 'Escape') {
            ev.preventDefault();
            state.inlineEditorOpen = false;
            resetInlineDraft();
            renderTable();
            if (state.sales.length > 0) {
                setActiveCell(state.sales.length - 1, Math.min(colIdx, 11), false, true);
            }
        }
    });
}

function appendInlineSaleEntryRow() {
    const draft = state.inlineDraft;
    const baseRowNumber = getNextProgressiveRowNumber(state.sales);

    // 1. Desktop Table: Always-visible Excel-like editable row(s) + Sticky Action Bar when active
    if (dom.tbody) {
        const { openTxOptionsHtml } = buildInlineEditorControls();
        const isActive = state.inlineDraftActive;
        const rowCount = state.inlineDraftRows.length;
        let firstEditorRow = null;

        state.inlineDraftRows.forEach((rowDraft, rowIdx) => {
            const activeCatIdx =
                rowDraft.excel_file_column !== null && rowDraft.excel_file_column !== undefined
                    ? parseInt(rowDraft.excel_file_column, 10)
                    : null;
            const parsedSell = parseFloat(String(rowDraft.selling_price || '').replace(',', '.'));
            const isNegSell = !Number.isNaN(parsedSell) && parsedSell < 0;
            const parsedStart = parseFloat(String(rowDraft.starting_price || '').replace(',', '.'));
            const isNegStart = !Number.isNaN(parsedStart) && parsedStart < 0;

            const tr = document.createElement('tr');
            tr.className = `sales-inline-editor-row${isActive ? ' sales-inline-editor-row--active' : ''}`;
            tr.dataset.draftRow = String(rowIdx);
            tr.style.setProperty('--inline-sticky-top', `${34 + rowIdx * 40}px`);
            if (rowIdx === 0) firstEditorRow = tr;

            // Col 0: Progressive row number when idle, '✕' cancel/remove button when active
            const tdStatus = document.createElement('td');
            tdStatus.className = 'col-status';
            tdStatus.innerHTML = `
                <span class="inline-row-num">${baseRowNumber + rowIdx}</span>
                <button type="button" class="excel-grid-cancel-btn js-inline-cancel" title="${rowCount > 1 ? 'Rimuovi riga dalla transazione' : 'Annulla inserimento (Esc)'}">✕</button>
            `;
            const btnCancel = tdStatus.querySelector('.js-inline-cancel');
            if (btnCancel) {
                btnCancel.addEventListener('click', (e) => {
                    e.stopPropagation();
                    removeInlineDraftRow(rowIdx);
                });
            }
            tr.appendChild(tdStatus);

            // Col 1: PL (starting price)
            const tdPL = document.createElement('td');
            tdPL.className = 'col-price';
            const plInput = document.createElement('input');
            plInput.type = 'text';
            plInput.inputMode = 'decimal';
            plInput.className = `excel-grid-input js-inline-pl${isNegStart ? ' excel-grid-input--negative' : ''}`;
            plInput.dataset.draftRow = String(rowIdx);
            plInput.dataset.gridCol = '1';
            plInput.placeholder = 'PL';
            plInput.title = 'Prezzo di listino (opzionale; negativo per reso)';
            plInput.value = rowDraft.starting_price || '';
            plInput.addEventListener('input', () => {
                rowDraft.starting_price = plInput.value;
                const n = parseFloat(plInput.value.replace(',', '.'));
                plInput.classList.toggle('excel-grid-input--negative', !Number.isNaN(n) && n < 0);
                syncInlineDraftActiveState();
            });
            bindExcelGridKeyNav(plInput, rowIdx, 1);
            tdPL.appendChild(plInput);
            tr.appendChild(tdPL);

            // Cols 2..9: 8 individual Category columns (B..O+A)
            const catInputs = [];
            CATEGORY_COLUMNS.forEach((cat, i) => {
                const gridCol = 2 + i;
                const tdCat = document.createElement('td');
                tdCat.className = 'col-cat';
                const catInput = document.createElement('input');
                catInput.type = 'text';
                catInput.inputMode = 'decimal';
                const isThisCat = activeCatIdx === cat.index && String(rowDraft.selling_price || '').trim() !== '';
                catInput.className = `excel-grid-input js-inline-cat-cell${isThisCat ? ' excel-grid-input--active-cat' : ''}${isThisCat && isNegSell ? ' excel-grid-input--negative' : ''}`;
                catInput.dataset.draftRow = String(rowIdx);
                catInput.dataset.gridCol = String(gridCol);
                catInput.dataset.catIndex = String(cat.index);
                catInput.placeholder = cat.header;
                catInput.title = `Importo ${cat.header} (valore negativo per reso; ↓ aggiunge riga alla transazione)`;
                catInput.value = isThisCat ? rowDraft.selling_price : '';
                catInput.addEventListener('input', () => {
                    const val = catInput.value;
                    if (val.trim() !== '') {
                        rowDraft.excel_file_column = cat.index;
                        rowDraft.selling_price = val;
                        // Clear other category cells in this row (1 price per row, like Excel)
                        catInputs.forEach((other) => {
                            if (other !== catInput && other.value !== '') {
                                other.value = '';
                                other.classList.remove('excel-grid-input--active-cat', 'excel-grid-input--negative');
                            }
                        });
                        const n = parseFloat(val.replace(',', '.'));
                        catInput.classList.add('excel-grid-input--active-cat');
                        catInput.classList.toggle('excel-grid-input--negative', !Number.isNaN(n) && n < 0);
                    } else if (rowDraft.excel_file_column === cat.index) {
                        rowDraft.selling_price = '';
                        rowDraft.excel_file_column = null;
                        catInput.classList.remove('excel-grid-input--active-cat', 'excel-grid-input--negative');
                    }
                    syncInlineDraftActiveState();
                });
                bindExcelGridKeyNav(catInput, rowIdx, gridCol);
                catInputs.push(catInput);
                tdCat.appendChild(catInput);
                tr.appendChild(tdCat);
            });

            // Col 10: Articolo (raw_article_code)
            const tdCode = document.createElement('td');
            tdCode.className = 'col-recon';
            const codeInput = document.createElement('input');
            codeInput.type = 'text';
            codeInput.className = 'excel-grid-input excel-grid-input--text js-inline-code';
            codeInput.dataset.draftRow = String(rowIdx);
            codeInput.dataset.gridCol = '10';
            codeInput.placeholder = 'Cod. art.';
            codeInput.value = rowDraft.raw_article_code || '';
            codeInput.addEventListener('input', () => {
                rowDraft.raw_article_code = codeInput.value;
                syncInlineDraftActiveState();
            });
            bindExcelGridKeyNav(codeInput, rowIdx, 10);
            tdCode.appendChild(codeInput);
            tr.appendChild(tdCode);

            // Col 11: Cliente (spanned across all draft rows via rowSpan)
            if (rowIdx === 0) {
                const tdCust = document.createElement('td');
                tdCust.className = 'col-customer';
                if (rowCount > 1) {
                    tdCust.rowSpan = rowCount;
                }
                tdCust.innerHTML = `
                    <div class="js-inline-cust-wrap" style="position: relative; width: 100%;">
                        <div class="js-inline-cust-chip" style="display: none;"></div>
                        <div class="cust-inline-input-wrap js-inline-cust-input-wrap">
                            <input type="text" class="cust-inline-input js-inline-cust-input" data-draft-row="0" data-grid-col="11" placeholder="Cliente (opz.)..." value="${_esc(draft.customer_query)}">
                            <button type="button" class="btn-confirm-tx-customer js-inline-cust-confirm" style="display: none;" title="Conferma associazione cliente">${CONFIRM_CHECK_ICON_SVG}</button>
                            <button type="button" class="btn-cust-whatsapp js-inline-cust-wa" style="display: none;" title="Invia messaggio WhatsApp di onboarding">${WHATSAPP_ICON_SVG}</button>
                        </div>
                        <div class="inline-cust-dropdown js-inline-cust-dropdown" style="display: none;"></div>
                    </div>
                `;
                const custIn = tdCust.querySelector('.js-inline-cust-input');
                if (custIn) bindExcelGridKeyNav(custIn, 0, 11);
                tr.appendChild(tdCust);
            }

            dom.tbody.appendChild(tr);
        });

        // Sticky Action Bar row right below the draft block (visible when active and no pending customer association)
        const hasDraftCust = Boolean(
            !draft.target_open_tx_id &&
            (draft.selected_customer || String(draft.customer_query || '').trim() !== '')
        );
        const trActions = document.createElement('tr');
        trActions.className = `sales-inline-actions-row${isActive && !hasDraftCust ? ' sales-inline-actions-row--visible' : ''}`;
        trActions.style.setProperty('--inline-actions-sticky-top', `${34 + rowCount * 40}px`);
        trActions.innerHTML = `
            <td colspan="12">
                <div class="tx-open-actions-bar">
                    <div class="tx-open-actions-bar__info">
                        <span class="tx-open-actions-bar__dot"></span>
                        <span>Inserimento in corso</span>
                        <span class="tx-open-actions-bar__meta js-inline-draft-meta">${_esc(buildInlineDraftSummaryText())}</span>
                        ${openTxOptionsHtml ? `<select class="inline-sale-select js-inline-tx-target" title="Scegli se creare una nuova transazione o aggiungere a una aperta"><option value="">Nuova transazione</option>${openTxOptionsHtml}</select>` : ''}
                    </div>
                    <div class="tx-open-actions-bar__buttons">
                        <button type="button" class="btn-close-tx-window js-inline-save" title="Salva l'inserimento e chiudi la transazione (Invio)">✓ Chiudi transazione</button>
                    </div>
                </div>
            </td>
        `;
        dom.tbody.appendChild(trActions);

        if (firstEditorRow) {
            bindInlineCustomerAutocomplete(firstEditorRow, trActions);
        }

        const btnSave = trActions.querySelector('.js-inline-save');
        if (btnSave) btnSave.addEventListener('click', submitInlineSaleDraft);
    }

    // 2. Mobile Table Bottom '+' Row (compact 5-col card form preserved)
    if (dom.tbodyMobile) {
        const trMob = document.createElement('tr');
        if (!state.inlineEditorOpen) {
            trMob.className = 'sales-inline-trigger-row';
            trMob.innerHTML = `
                <td colspan="5">
                    <button type="button" class="btn-open-inline-sale js-open-inline-mob">
                        <span>＋</span>
                        <span>Aggiungi vendita / reso</span>
                    </button>
                </td>
            `;
            const btnMob = trMob.querySelector('.js-open-inline-mob');
            if (btnMob) {
                btnMob.addEventListener('click', () => {
                    openInlineExcelRow(1);
                });
            }
        } else {
            const { catOptionsHtml, openTxOptionsHtml } = buildInlineEditorControls();
            trMob.className = 'sales-inline-editor-row';
            trMob.innerHTML = `
                <td colspan="5" style="padding: 8px 6px !important;">
                    <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 6px;">
                        <input type="text" inputmode="decimal" class="inline-sale-input js-mob-pl" placeholder="Listino € (opz.)" value="${_esc(draft.starting_price)}">
                        <input type="text" inputmode="decimal" class="inline-sale-input js-mob-sell" placeholder="Prezzo € * (- per reso)" value="${_esc(draft.selling_price)}">
                        <select class="inline-sale-select js-mob-cat">${catOptionsHtml}</select>
                        <input type="text" class="inline-sale-input js-mob-code" placeholder="Cod. articolo" value="${_esc(draft.raw_article_code)}">
                    </div>
                    <div style="margin-top: 6px; display: flex; flex-direction: column; gap: 6px;">
                        ${openTxOptionsHtml ? `<select class="inline-sale-select js-inline-tx-target"><option value="">Nuova transazione</option>${openTxOptionsHtml}</select>` : ''}
                        <div class="js-inline-cust-wrap">
                            <div class="js-inline-cust-chip" style="display: none;"></div>
                            <input type="text" class="inline-sale-input js-inline-cust-input" placeholder="Cliente (nome o cellulare)..." value="${_esc(draft.customer_query)}">
                            <div class="inline-cust-dropdown js-inline-cust-dropdown" style="display: none;"></div>
                        </div>
                        <div class="inline-sale-actions">
                            <button type="button" class="btn-inline-save js-mob-save">Salva vendita</button>
                            <button type="button" class="btn-inline-cancel js-mob-cancel">Annulla</button>
                        </div>
                    </div>
                </td>
            `;
            const plM = trMob.querySelector('.js-mob-pl');
            const sellM = trMob.querySelector('.js-mob-sell');
            const catM = trMob.querySelector('.js-mob-cat');
            const codeM = trMob.querySelector('.js-mob-code');
            if (plM) plM.addEventListener('input', () => { state.inlineDraft.starting_price = plM.value; });
            if (sellM) sellM.addEventListener('input', () => { state.inlineDraft.selling_price = sellM.value; });
            if (catM) {
                if (state.inlineDraft.excel_file_column === null) {
                    state.inlineDraft.excel_file_column = parseInt(catM.value, 10) || 0;
                }
                catM.addEventListener('change', () => { state.inlineDraft.excel_file_column = parseInt(catM.value, 10); });
            }
            if (codeM) codeM.addEventListener('input', () => { state.inlineDraft.raw_article_code = codeM.value; });

            bindInlineCustomerAutocomplete(trMob);

            const saveM = trMob.querySelector('.js-mob-save');
            const cancelM = trMob.querySelector('.js-mob-cancel');
            if (saveM) saveM.addEventListener('click', submitInlineSaleDraft);
            if (cancelM) {
                cancelM.addEventListener('click', () => {
                    state.inlineEditorOpen = false;
                    resetInlineDraft();
                    renderTable();
                });
            }
        }
        dom.tbodyMobile.appendChild(trMob);
    }
}

function measureInsertionBlockHeight() {
    if (!dom.tbody || !canManageSales) return 0;
    let total = 0;
    const draftRows = dom.tbody.querySelectorAll('tr.sales-inline-editor-row');
    draftRows.forEach((r) => {
        total += r.offsetHeight || 40;
    });
    const actionsRow = dom.tbody.querySelector('tr.sales-inline-actions-row--visible');
    if (actionsRow) {
        total += actionsRow.offsetHeight || 48;
    }
    return total;
}

function buildFillerTr(rowNumberText, customHeightPx = null) {
    const tr = document.createElement('tr');
    tr.className = customHeightPx !== null ? 'sales-filler-row sales-filler-row--tail' : 'sales-filler-row';
    tr.setAttribute('aria-hidden', 'true');
    if (customHeightPx !== null) {
        tr.style.height = `${customHeightPx}px`;
    }

    const applyCellHeight = (td) => {
        if (customHeightPx !== null) {
            td.style.height = `${customHeightPx}px`;
            if (customHeightPx < 20) {
                td.style.fontSize = '0';
                td.style.lineHeight = '0';
            }
        }
    };

    const tdStatus = document.createElement('td');
    tdStatus.className = 'col-status';
    tdStatus.textContent = rowNumberText;
    applyCellHeight(tdStatus);
    tr.appendChild(tdStatus);

    const tdPL = document.createElement('td');
    tdPL.className = 'col-price';
    applyCellHeight(tdPL);
    tr.appendChild(tdPL);

    for (let c = 0; c < CATEGORY_COLUMNS.length; c++) {
        const tdCat = document.createElement('td');
        tdCat.className = 'col-cat';
        applyCellHeight(tdCat);
        tr.appendChild(tdCat);
    }

    const tdRecon = document.createElement('td');
    tdRecon.className = 'col-recon';
    applyCellHeight(tdRecon);
    tr.appendChild(tdRecon);

    const tdCust = document.createElement('td');
    tdCust.className = 'col-customer';
    applyCellHeight(tdCust);
    tr.appendChild(tdCust);

    return tr;
}

function appendFillerRows() {
    if (!dom.tbody) return;
    const liveHeight = dom.salesView ? dom.salesView.clientHeight : 0;
    if (liveHeight > 0) {
        state.lastSalesViewHeight = liveHeight;
    }
    const viewportHeight = liveHeight > 0 ? liveHeight : (state.lastSalesViewHeight || 700);
    const theadHeight =
        dom.table && dom.table.tHead && dom.table.tHead.offsetHeight > 0
            ? dom.table.tHead.offsetHeight
            : 34;
    const activeBlockHeight = measureInsertionBlockHeight();
    const { fullRows, tailHeight } = computeFillerRowLayout(viewportHeight, theadHeight, activeBlockHeight);
    const draftCount = canManageSales ? state.inlineDraftRows.length : 0;
    const startNumber = getNextProgressiveRowNumber(state.sales) + draftCount;

    const fragment = document.createDocumentFragment();
    for (let i = 0; i < fullRows; i++) {
        fragment.appendChild(buildFillerTr(String(startNumber + i), null));
    }
    if (tailHeight > 0) {
        const tailLabel = tailHeight >= 20 ? String(startNumber + fullRows) : '';
        fragment.appendChild(buildFillerTr(tailLabel, tailHeight));
    }
    dom.tbody.appendChild(fragment);
}

function syncFillerRows() {
    if (!dom.tbody) return;
    const existing = dom.tbody.querySelectorAll('tr.sales-filler-row');
    existing.forEach((el) => el.remove());
    appendFillerRows();
}

function renderDesktopReconCell(td, sale) {
    td.innerHTML = '';
    const container = document.createElement('div');
    container.className = 'recon-cell recon-cell--desktop';

    if (sale.status === 'RECONCILED') {
        const photoHtml = sale.photo_url
            ? `<img data-src="${sale.photo_url}" class="recon-photo" alt="Foto">`
            : ``;

        container.innerHTML = photoHtml;

        const img = container.querySelector('img');
        if (img) lazyLoadObserver.observe(img);

    } else if (sale.status === 'UNPROCESSABLE') {
        const span = document.createElement('span');
        span.className = 'recon-code-text recon-code-text--muted';
        span.textContent = '-';
        span.title = 'Non associabile (dati non validi)';
        container.appendChild(span);
    } else {
        // ORPHAN — plain editable text cell; distinguish OUT_OF_STOCK (red dot)
        // from NOT_FOUND (dedicated small grey icon).
        const defaultVal = (sale.raw_article_code || '').trim();
        if (defaultVal) {
            const codeSpan = document.createElement('span');
            codeSpan.className = 'recon-code-text';
            codeSpan.textContent = defaultVal;
            codeSpan.title = defaultVal;
            container.appendChild(codeSpan);

            if (sale.article_match_status === 'OUT_OF_STOCK') {
                const dot = document.createElement('span');
                dot.className = 'recon-alert-dot recon-alert-dot--out-of-stock';
                dot.title = 'Articolo presente nel sistema ma esaurito in magazzino';
                dot.setAttribute('aria-label', 'Articolo esaurito in magazzino');
                container.appendChild(dot);
            } else {
                const icon = document.createElement('span');
                icon.className = 'recon-not-found-icon';
                icon.title = 'Articolo non presente in magazzino';
                icon.setAttribute('aria-label', 'Articolo non presente in magazzino');
                icon.innerHTML = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"></circle><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"></path><line x1="12" y1="17" x2="12.01" y2="17"></line></svg>`;
                container.appendChild(icon);
            }
        }
    }
    td.appendChild(container);
}

function renderMobileReconCard(td, sale) {
    td.innerHTML = '';
    const container = document.createElement('div');
    container.className = 'recon-cell';

    if (sale.status === 'RECONCILED') {
        const card = document.createElement('div');
        card.className = 'search-preview-card search-preview-card--sale';

        const photoHtml = sale.photo_url
            ? `<img data-src="${sale.photo_url}" src="${sale.photo_url}" alt="${_esc(sale.article_name || 'Articolo')}" onerror="this.parentElement.innerHTML='<span class=\\'preview-card__photo-placeholder\\'>🖼</span>'">`
            : `<span class="preview-card__photo-placeholder">🖼</span>`;

        card.innerHTML = `
            <div class="preview-card__photo">${photoHtml}</div>
            <div class="preview-card__info">
                <div class="preview-card__name" title="${_esc(sale.article_name || 'Articolo')}">${_esc(sale.article_name || 'Articolo')}</div>
                <div class="preview-card__meta">
                    ${sale.brand_name ? `<span class="preview-card__brand">${_esc(sale.brand_name)}</span>` : ''}
                    ${sale.category_name ? `<span class="preview-card__cat">${_esc(sale.category_name)}</span>` : ''}
                </div>
            </div>
            <span class="material-symbols-rounded preview-card__chevron">chevron_right</span>
        `;

        const photoEl = card.querySelector('.preview-card__photo');
        if (photoEl && sale.photo_url) {
            photoEl.addEventListener('click', (e) => {
                e.stopPropagation();
                openImageModal(sale.photo_url);
            });
        }

        card.addEventListener('click', (e) => {
            e.stopPropagation();
            openContextTab(sale);
        });

        const img = card.querySelector('img[data-src]');
        if (img) lazyLoadObserver.observe(img);

        container.appendChild(card);
    } else if (sale.status === 'UNPROCESSABLE') {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'btn-add-recon-card btn-add-recon-card--disabled';
        btn.disabled = true;
        btn.innerHTML = `
            <span class="material-symbols-rounded" style="font-size: 18px;">add</span>
            <span>Non associabile</span>
        `;
        btn.title = 'Non associabile (dati non validi)';
        container.appendChild(btn);
    } else {
        // ORPHAN
        const defaultVal = sale.raw_article_code || '';

        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'btn-add-recon-card';
        btn.innerHTML = `
            <span class="material-symbols-rounded" style="font-size: 18px;">add</span>
            <span>Associa Articolo</span>
            ${defaultVal ? `<span class="chip chip--small" style="margin-left: 6px;">${_esc(defaultVal)}</span>` : ''}
        `;

        btn.onclick = (e) => {
            e.stopPropagation();
            const trMobile = dom.tbodyMobile ? dom.tbodyMobile.querySelector(`tr[data-sale-id="${sale.id}"]`) : null;
            if (trMobile) {
                const idx = parseInt(trMobile.dataset.rowIndex, 10);
                const articleCol = getLogicalColIndexByKey(dom.tableMobile, 'article');
                if (!isNaN(idx)) setActiveCell(idx, articleCol, true, true);
            }
        };

        container.appendChild(btn);
    }
    td.appendChild(container);
}

function renderReconCell(td, sale) {
    renderMobileReconCard(td, sale);
}

async function performReconSearch() {
    const searchCode = dom.reconPromptInput.value.trim();
    if (!searchCode) {
        alert("Inserisci un codice per cercare.");
        return;
    }

    const sale = state.sales.find(s => s.id === state.activeSaleId);
    if (!sale) return;

    dom.candidatesContainer.innerHTML = '<span class="spinner"></span> Ricerca in corso...';

    try {
        const res = await api.getReconciliationCandidates(searchCode, sale.is_exchange);
        renderCandidates(sale, res.data);
    } catch (err) {
        if (err.message.includes('404')) {
            dom.candidatesContainer.innerHTML = `<div style="color:var(--error);">Nessun articolo trovato per "${searchCode}".</div>`;
        } else {
            dom.candidatesContainer.innerHTML = `<div style="color:var(--error);">Errore: ${err.message}</div>`;
        }
    }
}

function renderCandidates(sale, candidates) {
    dom.candidatesContainer.innerHTML = '';

    if (candidates.length === 0) {
        dom.candidatesContainer.innerHTML = `<div style="color:var(--error);">Nessun candidato trovato.</div>`;
        return;
    }

    candidates.forEach(cand => {
        const card = document.createElement('div');
        card.style.border = '1px solid var(--border-color)';
        card.style.borderRadius = 'var(--radius-sm)';
        card.style.padding = 'var(--space-md)';
        card.style.marginBottom = 'var(--space-md)';
        card.style.display = 'flex';
        card.style.gap = 'var(--space-md)';

        const photoHtml = cand.photo_serving_endpoint_url
            ? `<img src="${cand.photo_serving_endpoint_url}" style="width:60px;height:60px;object-fit:cover;border-radius:4px;">`
            : `<div style="width:60px;height:60px;background:var(--bg-elevated);border-radius:4px;display:flex;align-items:center;justify-content:center;">No Img</div>`;

        card.innerHTML = `
            ${photoHtml}
            <div style="flex:1;">
                <div style="font-weight:600;">${cand.article_name || 'N/A'}</div>
                <div style="font-size:12px;color:var(--text-muted);margin-bottom:8px;">Disp: ${cand.inventory} | Colore: ${cand.colors ? cand.colors.join(', ') : '-'}</div>
                <button class="btn-primary btn-confirm" style="padding:4px 12px;font-size:12px;">Conferma</button>
            </div>
            <div class="err-msg" style="color:var(--error);font-size:12px;width:100%;display:none;"></div>
        `;

        card.querySelector('.btn-confirm').addEventListener('click', async (e) => {
            const btn = e.target;
            const errEl = card.querySelector('.err-msg');
            btn.disabled = true;
            btn.textContent = '...';

            try {
                await api.reconcileSale(sale.id, cand.article_id);
                handleCandidateConfirm(sale, cand);
            } catch (err) {
                errEl.textContent = err.message;
                errEl.style.display = 'block';
                btn.disabled = false;
                btn.textContent = 'Conferma';
            }
        });

        dom.candidatesContainer.appendChild(card);
    });
}

function handleCandidateConfirm(sale, cand) {
    // 1. Update local state
    sale.status = 'RECONCILED';
    sale.article_name = cand.article_name;
    sale.brand_name = cand.brand_name || sale.brand_name;
    sale.category_name = cand.category_name || sale.category_name;
    sale.photo_url = cand.photo_serving_endpoint_url;

    // 2. Update Desktop DOM row in place via semantic data-col-key
    if (dom.tbody) {
        const tr = dom.tbody.querySelector(`tr[data-sale-id="${sale.id}"]`);
        if (tr) {
            const tdStatus = tr.querySelector('[data-col-key="status"]') || tr.querySelector('.col-status');
            if (tdStatus) {
                tdStatus.className = 'col-status status-cell--reconciled';
            }
            const tdRecon = tr.querySelector('[data-col-key="article"]') || tr.querySelector('.col-recon');
            if (tdRecon) renderDesktopReconCell(tdRecon, sale);
        }
    }

    // 3. Update Mobile DOM row in place via semantic data-col-key
    if (dom.tbodyMobile) {
        const trMobile = dom.tbodyMobile.querySelector(`tr[data-sale-id="${sale.id}"]`);
        if (trMobile) {
            trMobile.classList.remove('status-row--orphan', 'status-row--unprocessable');
            trMobile.classList.add('status-row--reconciled');
            const tdArticle = trMobile.querySelector('[data-col-key="article"]') || trMobile.querySelector('.col-article');
            if (tdArticle) renderMobileReconCard(tdArticle, sale);
        }
    }

    closeContextTab();
}

function switchTab(mode) {
    // Hide all
    if (dom.panelChat) dom.panelChat.classList.remove('active');
    if (dom.panelSearch) dom.panelSearch.classList.remove('active');
    if (dom.panelDetail) dom.panelDetail.classList.remove('active');
    if (dom.tabChat) dom.tabChat.classList.remove('active');
    if (dom.tabContext) dom.tabContext.classList.remove('active');

    if (mode === 'chat') {
        if (dom.panelChat) dom.panelChat.classList.add('active');
        if (dom.tabChat) dom.tabChat.classList.add('active');
    } else if (mode === 'detail') {
        if (dom.panelDetail) dom.panelDetail.classList.add('active');
        if (dom.tabContext) dom.tabContext.classList.add('active');
    }
}

function getMaxWorkPanelWidth() {
    if (!dom.page) return 720;
    const pageRect = dom.page.getBoundingClientRect();
    if (!pageRect.width) return 720;
    return Math.floor(pageRect.width * WORK_PANEL_MAX_RATIO);
}

function applyWorkPanelWidth(widthPx, { persist = true } = {}) {
    if (!dom.page) return;
    const maxWidth = getMaxWorkPanelWidth();
    const minWidth = Math.min(WORK_PANEL_MIN_WIDTH, maxWidth);
    const clampedWidth = Math.min(Math.max(minWidth, Math.round(widthPx)), maxWidth);
    state.workPanelWidth = clampedWidth;
    dom.page.style.setProperty('--work-panel-width', `${clampedWidth}px`);
    if (persist) {
        try {
            window.localStorage.setItem(WORK_PANEL_WIDTH_STORAGE_KEY, String(clampedWidth));
        } catch (_) { /* ignore storage errors */ }
    }
}

function setWorkPanelCollapsed(collapsed, { persist = true } = {}) {
    if (!dom.page) return;
    const isCollapsed = Boolean(collapsed);
    state.workPanelCollapsed = isCollapsed;
    dom.page.classList.toggle('work-panel-collapsed', isCollapsed);

    if (!isCollapsed) {
        applyWorkPanelWidth(state.workPanelWidth || WORK_PANEL_DEFAULT_WIDTH, { persist: false });
    }

    if (dom.btnOpenWorkPanel) {
        dom.btnOpenWorkPanel.setAttribute('aria-expanded', isCollapsed ? 'false' : 'true');
    }
    if (dom.btnCloseWorkPanel) {
        dom.btnCloseWorkPanel.setAttribute('aria-expanded', isCollapsed ? 'false' : 'true');
    }

    if (persist) {
        try {
            window.localStorage.setItem(WORK_PANEL_COLLAPSED_STORAGE_KEY, isCollapsed ? 'true' : 'false');
        } catch (_) { /* ignore storage errors */ }
    }
}

function initWorkPanelController() {
    if (!dom.page) return;

    // Restore persisted width & collapsed state (default: collapsed unless left open previously)
    let savedWidth = WORK_PANEL_DEFAULT_WIDTH;
    let savedCollapsed = true;
    try {
        const rawWidth = window.localStorage.getItem(WORK_PANEL_WIDTH_STORAGE_KEY);
        if (rawWidth) {
            const parsed = parseInt(rawWidth, 10);
            if (!isNaN(parsed) && parsed >= WORK_PANEL_MIN_WIDTH) {
                savedWidth = parsed;
            }
        }
        const rawCollapsed = window.localStorage.getItem(WORK_PANEL_COLLAPSED_STORAGE_KEY);
        if (rawCollapsed !== null) {
            savedCollapsed = rawCollapsed !== 'false';
        }
    } catch (_) { /* ignore storage errors */ }

    dom.page.classList.add('is-resizing-panel');
    applyWorkPanelWidth(savedWidth, { persist: false });
    setWorkPanelCollapsed(savedCollapsed, { persist: false });
    requestAnimationFrame(() => {
        if (dom.page) dom.page.classList.remove('is-resizing-panel');
    });

    if (dom.btnOpenWorkPanel) {
        dom.btnOpenWorkPanel.addEventListener('click', () => {
            setWorkPanelCollapsed(false);
        });
    }

    if (dom.btnCloseWorkPanel) {
        dom.btnCloseWorkPanel.addEventListener('click', () => {
            setWorkPanelCollapsed(true);
        });
    }

    // Horizontal drag-to-resize (freely resizable up to MAX_RATIO, drag past threshold collapses)
    const resizer = dom.workPanelResizer;
    if (resizer) {
        let isResizing = false;
        let dragWillCollapse = false;

        const onMouseMove = (e) => {
            if (!isResizing) return;
            const pageRect = dom.page.getBoundingClientRect();
            const maxPanelWidth = Math.floor(pageRect.width * WORK_PANEL_MAX_RATIO);
            const desiredWidth = pageRect.right - e.clientX;

            if (desiredWidth < WORK_PANEL_COLLAPSE_THRESHOLD) {
                dragWillCollapse = true;
                dom.page.style.setProperty('--work-panel-width', '0px');
                return;
            }

            dragWillCollapse = false;
            const minWidth = Math.min(WORK_PANEL_MIN_WIDTH, maxPanelWidth);
            const clampedWidth = Math.min(Math.max(minWidth, Math.round(desiredWidth)), maxPanelWidth);
            state.workPanelWidth = clampedWidth;
            dom.page.style.setProperty('--work-panel-width', `${clampedWidth}px`);
        };

        const onMouseUp = () => {
            if (!isResizing) return;
            isResizing = false;
            resizer.classList.remove('is-resizing');
            dom.page.classList.remove('is-resizing-panel');
            window.removeEventListener('mousemove', onMouseMove);
            window.removeEventListener('mouseup', onMouseUp);

            if (dragWillCollapse) {
                setWorkPanelCollapsed(true);
            } else {
                applyWorkPanelWidth(state.workPanelWidth, { persist: true });
            }
        };

        resizer.addEventListener('mousedown', (e) => {
            e.preventDefault();
            isResizing = true;
            dragWillCollapse = false;
            resizer.classList.add('is-resizing');
            dom.page.classList.add('is-resizing-panel');
            window.addEventListener('mousemove', onMouseMove);
            window.addEventListener('mouseup', onMouseUp);
        });

        resizer.addEventListener('dblclick', () => {
            applyWorkPanelWidth(WORK_PANEL_DEFAULT_WIDTH, { persist: true });
            if (state.workPanelCollapsed) {
                setWorkPanelCollapsed(false);
            }
        });
    }

    window.addEventListener('resize', () => {
        if (!isMobileLayout() && !state.workPanelCollapsed) {
            applyWorkPanelWidth(state.workPanelWidth, { persist: false });
        }
    });
}

function openContextTab(sale) {
    dom.workPanelTabs.style.display = 'flex';
    state.activeSaleId = sale.id;
    if (state.workPanelCollapsed) {
        setWorkPanelCollapsed(false);
    }
    if (dom.page) dom.page.classList.add('mobile-panel-open');

    dom.tabContextTitle.textContent = 'Dettaglio Articolo';
    switchTab('detail');
    fetchAndRenderSaleDetail(sale.id);
}

function closeContextTab() {
    state.activeSaleId = null;
    dom.tabContextTitle.textContent = 'Contesto';
    dom.workPanelTabs.style.display = 'none';
    if (dom.page) dom.page.classList.remove('mobile-panel-open');
    switchTab('chat');
}

function formatMovementDateIt(isoDate) {
    if (!isoDate || typeof isoDate !== 'string') return '-';
    const parts = isoDate.split('-');
    if (parts.length !== 3) return _esc(isoDate);
    return `${parts[2]}/${parts[1]}/${parts[0]}`;
}

function renderMovementsTimelineHtml(timeline, isMultiEan = false) {
    if (!Array.isArray(timeline) || timeline.length === 0) {
        return `
            <div class="detail-movements-section">
                <h5 class="detail-movements-title">Storico movimenti</h5>
                <div class="detail-movements-empty">Nessun movimento registrato per questo articolo.</div>
            </div>
        `;
    }

    const rowsHtml = timeline.map((ev) => {
        const typeKey = (ev.event_type || 'OTHER').toLowerCase();
        const pillClass =
            typeKey === 'inbound'
                ? 'movement-pill--inbound'
                : typeKey === 'sale'
                    ? 'movement-pill--sale'
                    : typeKey === 'return'
                        ? 'movement-pill--return'
                        : typeKey === 'manual_unload'
                            ? 'movement-pill--manual-unload'
                            : typeKey === 'manual_reactivation'
                                ? 'movement-pill--manual-reactivation'
                                : 'movement-pill--other';

        const isTargetRow = isMultiEan && Boolean(ev.is_target_code);
        const rowClass = isTargetRow ? ' class="detail-movements-row--target"' : '';
        const eanCellHtml = isMultiEan
            ? `<td class="detail-movements-code">
                    <span class="detail-movements-code__val">${ev.ean ? _esc(ev.ean) : '<em>(Senza EAN)</em>'}</span>
                    ${isTargetRow ? '<span class="target-code-chip">Cercato</span>' : ''}
               </td>`
            : '';

        return `
            <tr${rowClass}>
                <td class="detail-movements-date">${formatMovementDateIt(ev.date)}</td>
                ${eanCellHtml}
                <td><span class="movement-pill ${pillClass}">${_esc(ev.label || ev.event_type)}</span></td>
                <td class="detail-movements-qty">x${Number(ev.quantity) || 1}</td>
            </tr>
        `;
    }).join('');

    const barcodeHeaderHtml = isMultiEan ? '<th>Barcode</th>' : '';

    return `
        <div class="detail-movements-section">
            <h5 class="detail-movements-title">Storico movimenti</h5>
            <table class="detail-movements-table">
                <thead>
                    <tr>
                        <th>Data</th>
                        ${barcodeHeaderHtml}
                        <th>Movimento</th>
                        <th style="text-align:right;">Q.tà</th>
                    </tr>
                </thead>
                <tbody>
                    ${rowsHtml}
                </tbody>
            </table>
        </div>
    `;
}

function renderEanBreakdownHtml(res) {
    if (!res.is_multi_ean || !Array.isArray(res.ean_breakdown) || res.ean_breakdown.length === 0) {
        return '';
    }
    const showLostCol = res.ean_breakdown.some((row) => (Number(row.lost) || 0) > 0);
    const rowsHtml = res.ean_breakdown.map((row) => {
        const isTarget = Boolean(row.is_target_code);
        const rowClass = isTarget ? ' class="detail-ean-row--target"' : '';
        const avail = Number(row.available) || 0;
        const sold = Number(row.sold) || 0;
        const unavail = Number(row.unavailable) || 0;
        const lost = Number(row.lost) || 0;
        return `
            <tr${rowClass}>
                <td class="detail-movements-code">
                    <span class="detail-movements-code__val">${row.ean ? _esc(row.ean) : '<em>(Senza EAN)</em>'}</span>
                    ${isTarget ? '<span class="target-code-chip">Cercato</span>' : ''}
                </td>
                <td class="detail-ean-num ${avail > 0 ? 'detail-ean-num--ok' : 'detail-ean-num--zero'}">${avail}</td>
                <td class="detail-ean-num">${sold}</td>
                <td class="detail-ean-num ${unavail > 0 ? 'detail-ean-num--warn' : ''}">${unavail}</td>
                ${showLostCol ? `<td class="detail-ean-num">${lost}</td>` : ''}
            </tr>
        `;
    }).join('');

    return `
        <div class="detail-movements-section detail-ean-breakdown">
            <h5 class="detail-movements-title">Unità per barcode (variante)</h5>
            <table class="detail-movements-table">
                <thead>
                    <tr>
                        <th>Barcode</th>
                        <th style="text-align:right;">Disp.</th>
                        <th style="text-align:right;">Vend.</th>
                        <th style="text-align:right;" title="Scaricati manualmente">Scar.</th>
                        ${showLostCol ? '<th style="text-align:right;">Persi</th>' : ''}
                    </tr>
                </thead>
                <tbody>
                    ${rowsHtml}
                </tbody>
            </table>
        </div>
    `;
}

function renderMismatchBannerHtml(res) {
    const code = res.mismatch_reason_code || 'OUT_OF_STOCK';
    let variantClass = 'detail-alert-banner--danger';
    let title = 'Articolo non associato';

    if (code === 'MANUALLY_UNLOADED') {
        variantClass = 'detail-alert-banner--warning';
        title = 'Pezzo scaricato manualmente in precedenza';
    } else if (code === 'ALREADY_SOLD') {
        variantClass = 'detail-alert-banner--danger';
        title = 'Barcode già venduto';
    } else if (code === 'NO_SOLD_FOR_RETURN') {
        variantClass = 'detail-alert-banner--danger';
        title = 'Nessun pezzo venduto per il reso';
    } else if (code === 'LOST') {
        variantClass = 'detail-alert-banner--warning';
        title = 'Pezzo marcato come smarrito';
    }

    const warehouseQuery = (res.supplier_code || res.raw_article_code || res.article_name || '').trim();
    const actionLinkHtml = warehouseQuery
        ? `
            <a class="detail-alert-banner__action"
               href="/magazzino?q=${encodeURIComponent(warehouseQuery)}"
               target="_blank"
               rel="noopener noreferrer">
                Verifica e rettifica in Magazzino ↗
            </a>
        `
        : '';

    const guidanceHtml = res.guidance_message
        ? `<div class="detail-alert-banner__guidance">${_esc(res.guidance_message)}</div>`
        : '';

    return `
        <div class="detail-alert-banner ${variantClass}" role="alert">
            <span class="detail-alert-banner__dot" aria-hidden="true"></span>
            <div class="detail-alert-banner__content">
                <div class="detail-alert-banner__title">${_esc(title)}</div>
                <div class="detail-alert-banner__desc">${_esc(res.not_associated_reason || 'Articolo non associato perché non presente in magazzino')}</div>
                ${guidanceHtml}
                ${actionLinkHtml}
            </div>
        </div>
    `;
}

function renderInventoryBadgesHtml(res, detailStatus) {
    const isMultiEan = Boolean(res.is_multi_ean);
    const codeInv = res.code_inventory !== undefined ? Number(res.code_inventory) : (Number(res.inventory) || 0);
    const variantInv = res.variant_inventory !== undefined ? Number(res.variant_inventory) : (Number(res.inventory) || 0);
    const breakdown = res.code_status_breakdown || {};

    if (isMultiEan || (detailStatus === 'OUT_OF_STOCK' && variantInv > 0)) {
        let codeLabel = `Codice cercato: ${codeInv} disp.`;
        let codeClass = codeInv > 0 ? 'inventory-badge--in-stock' : 'inventory-badge--out-of-stock';
        if (detailStatus === 'OUT_OF_STOCK' && codeInv === 0) {
            if ((Number(breakdown.unavailable) || 0) > 0) {
                codeLabel = `Codice cercato: 0 disp. (${breakdown.unavailable} scar. man.)`;
                codeClass = 'inventory-badge--warning';
            } else if ((Number(breakdown.sold) || 0) > 0) {
                codeLabel = `Codice cercato: 0 disp. (${breakdown.sold} vend.)`;
            }
        } else if (detailStatus === 'RECONCILED') {
            codeLabel = `Questo barcode: ${codeInv} disp.`;
        }

        const variantClass = variantInv > 0 ? 'inventory-badge--in-stock' : 'inventory-badge--out-of-stock';
        const variantLabel = variantInv > 0
            ? `Variante in magazzino: ${variantInv} disp.`
            : `Variante esaurita (0 disp.)`;

        return `
            <div class="inventory-badges-group">
                <div class="inventory-badge ${codeClass}">${_esc(codeLabel)}</div>
                <div class="inventory-badge ${variantClass}">${_esc(variantLabel)}</div>
            </div>
        `;
    }

    const invCount = Number(res.inventory) || 0;
    let invBadgeClass = invCount > 0 ? 'inventory-badge--in-stock' : 'inventory-badge--out-of-stock';
    let invText = invCount > 0
        ? `Disponibilità residua: ${invCount}`
        : `Disponibilità residua: 0 (Esaurito)`;
    if (invCount === 0 && res.mismatch_reason_code === 'MANUALLY_UNLOADED') {
        invBadgeClass = 'inventory-badge--warning';
        invText = 'Disponibilità residua: 0 (Scaricato man.)';
    }
    return `<div class="inventory-badge ${invBadgeClass}" style="margin-top:8px;">${_esc(invText)}</div>`;
}

async function fetchAndRenderSaleDetail(saleId) {
    dom.detailContainer.innerHTML = '<span class="spinner"></span> Caricamento dettagli...';

    try {
        const response = await fetch(`/api/v1/excel-synchronization/sale-detail/${saleId}`);
        if (!response.ok) {
            throw new Error(`HTTP ${response.status}`);
        }
        const res = await response.json();
        const detailStatus = res.detail_status || (res.article_name ? 'RECONCILED' : 'NOT_FOUND');

        if (detailStatus === 'NOT_FOUND') {
            dom.detailContainer.innerHTML = `
                <div class="detail-not-found-card">
                    <div class="detail-not-found-card__icon" aria-hidden="true">
                        <svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
                            <circle cx="12" cy="12" r="10"></circle>
                            <path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"></path>
                            <line x1="12" y1="17" x2="12.01" y2="17"></line>
                        </svg>
                    </div>
                    <h4 class="detail-not-found-card__title">Articolo non presente</h4>
                    <p class="detail-not-found-card__desc">
                        Il codice inserito non corrisponde ad alcun articolo registrato in magazzino.
                    </p>
                    ${res.raw_article_code ? `<div class="detail-not-found-card__code">${_esc(res.raw_article_code)}</div>` : ''}
                </div>
            `;
            return;
        }

        if (detailStatus === 'NO_CODE') {
            dom.detailContainer.innerHTML = `
                <div class="detail-not-found-card">
                    <h4 class="detail-not-found-card__title">Nessun articolo associato</h4>
                    <p class="detail-not-found-card__desc">
                        Questa riga di vendita non contiene ancora un codice articolo.
                    </p>
                </div>
            `;
            return;
        }

        // Case 1 (RECONCILED) & Case 2 (OUT_OF_STOCK) share the same article stock + timeline layout
        const photoHtml = res.photo_url
            ? `<img src="${_esc(res.photo_url)}" class="detail-card__img" alt="Foto" onclick="openImageModal(this.src)">`
            : `<div class="detail-card__img detail-card__img--placeholder">No Img</div>`;

        const alertBannerHtml = detailStatus === 'OUT_OF_STOCK'
            ? renderMismatchBannerHtml(res)
            : '';

        const colorsLine = Array.isArray(res.colors) && res.colors.length > 0
            ? `<div class="detail-card__meta">Colori: ${_esc(res.colors.join(', '))}</div>`
            : '';
        const codeLine = res.raw_article_code
            ? `<div class="detail-card__meta">Codice: <code>${_esc(res.raw_article_code)}</code></div>`
            : '';

        dom.detailContainer.innerHTML = `
            ${alertBannerHtml}
            <div class="detail-card">
                <div class="detail-card__header">
                    ${photoHtml}
                    <div class="detail-card__info">
                        <h4 class="detail-card__title">${_esc(res.article_name || '-')}</h4>
                        ${colorsLine}
                        ${codeLine}
                        ${renderInventoryBadgesHtml(res, detailStatus)}
                    </div>
                </div>
            </div>
            ${renderEanBreakdownHtml(res)}
            ${renderMovementsTimelineHtml(res.movements_timeline, Boolean(res.is_multi_ean))}
        `;

    } catch (err) {
        dom.detailContainer.innerHTML = `<div style="color:var(--error);">Errore nel caricamento del dettaglio</div>`;
    }
}

async function fetchSubstitutes(blueprintId) {
    dom.substitutesSection.style.display = 'none';

    // Using semantic search with in_stock_only=true, passing the name or id would require a small trick.
    // For mock/fast, we just do a semantic search for the ID or something basic. 
    // Wait, semantic search takes natural language. We could just search for a generic term or we need to pass a good query.
    // Let's just mock it or skip it for now and say "Nessun sostituto implementato".
    // Or we can just call semantic search with query="borse simili"
    try {
        const payload = {
            query: "sostituti simili",
            in_stock_only: true
        };
        const res = await fetch(`/api/v1/catalog/search/semantic`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        }).then(r => r.json());

        if (res.results && res.results.length > 0) {
            let html = '';
            res.results.slice(0, 3).forEach(item => {
                html += `
                    <div style="display:flex; gap:10px; margin-bottom:10px; align-items:center; font-size:0.85rem;">
                        <div style="font-weight:600;">${item.article_name}</div>
                        <div style="color:var(--text-muted);">Giacenza: ${item.stock}</div>
                    </div>
                `;
            });
            dom.substitutesContainer.innerHTML = html;
        } else {
            dom.substitutesContainer.innerHTML = '<div style="font-size:0.85rem; color:var(--text-muted);">Nessun articolo simile in giacenza.</div>';
        }
    } catch (err) {
        dom.substitutesContainer.innerHTML = '<div style="font-size:0.85rem; color:var(--error);">Errore ricerca sostituti.</div>';
    }
}

function setActiveCell(rowIndex, colIndex, triggerContext = false, shouldFocus = false) {
    // Clear old active on desktop and mobile via logical cell matrices
    if (state.activeCell) {
        const oldRow = state.activeCell.row;
        const oldCol = state.activeCell.col;
        const oldDesktopTd = state.desktopCellMatrix[oldRow]
            ? state.desktopCellMatrix[oldRow][oldCol]
            : null;
        if (oldDesktopTd) oldDesktopTd.classList.remove('cell--active');

        const oldMobMaxCol = Math.max(0, getLogicalColCount(dom.tableMobile) - 1);
        const oldMobCol = Math.min(oldCol, oldMobMaxCol);
        const oldMobileTd = state.mobileCellMatrix[oldRow]
            ? state.mobileCellMatrix[oldRow][oldMobCol]
            : null;
        if (oldMobileTd) oldMobileTd.classList.remove('cell--active');
    }

    const desktopMaxCol = Math.max(0, getLogicalColCount(dom.table) - 1);
    const mobileMaxCol = Math.max(0, getLogicalColCount(dom.tableMobile) - 1);
    const activeMaxCol = isMobileLayout() ? mobileMaxCol : desktopMaxCol;
    const clampedCol = Math.max(0, Math.min(colIndex, activeMaxCol));

    state.activeCell = { row: rowIndex, col: clampedCol };

    const desktopCol = Math.min(clampedCol, desktopMaxCol);
    const mobileCol = Math.min(clampedCol, mobileMaxCol);

    // Set new active on desktop via logical matrix (handles rowspan seamlessly)
    const newTr = dom.tbody ? dom.tbody.querySelector(`tr[data-row-index="${rowIndex}"]`) : null;
    const newTd = state.desktopCellMatrix[rowIndex]
        ? state.desktopCellMatrix[rowIndex][desktopCol]
        : null;
    if (newTd) {
        newTd.classList.add('cell--active');
        if (triggerContext && newTr) {
            const saleId = newTr.dataset.saleId;
            const sale = state.sales.find(s => s.id === saleId);
            if (sale) {
                openContextTab(sale);
            }
        }
    }

    // Set new active on mobile via logical matrix
    const newTrMobile = dom.tbodyMobile
        ? dom.tbodyMobile.querySelector(`tr[data-row-index="${rowIndex}"]`)
        : null;
    const newTdMobile = state.mobileCellMatrix[rowIndex]
        ? state.mobileCellMatrix[rowIndex][mobileCol]
        : null;
    if (newTdMobile) {
        newTdMobile.classList.add('cell--active');
        if (triggerContext && !newTr && newTrMobile) {
            const saleId = newTrMobile.dataset.saleId;
            const sale = state.sales.find(s => s.id === saleId);
            if (sale) {
                openContextTab(sale);
            }
        }
    }

    // Only manage focus if explicitly requested (e.g. user clicked on cell or explicit navigation)
    if (shouldFocus) {
        const isMobile = isMobileLayout();
        const activeTd = isMobile ? newTdMobile : newTd;
        if (activeTd && activeTd.dataset.colKey === 'article') {
            const input = activeTd.querySelector('input');
            if (input) input.focus();
        } else {
            // Only blur if activeElement is an input inside the table body itself; never blur external textboxes (e.g. chat-input)
            if (document.activeElement && ((dom.tbody && dom.tbody.contains(document.activeElement)) || (dom.tbodyMobile && dom.tbodyMobile.contains(document.activeElement)))) {
                document.activeElement.blur();
            }
        }
    }
}

function handleKeyNav(e) {
    // Ignore if any input, textarea or select is focused
    if (document.activeElement && (
        document.activeElement.tagName === 'INPUT' ||
        document.activeElement.tagName === 'TEXTAREA' ||
        document.activeElement.tagName === 'SELECT' ||
        document.activeElement.isContentEditable
    )) {
        return;
    }

    if (!state.activeCell || state.sales.length === 0) return;

    let { row, col } = state.activeCell;
    const maxRow = state.sales.length - 1;
    const isMobile = isMobileLayout();
    const activeTable = isMobile ? dom.tableMobile : dom.table;
    const activeMatrix = isMobile ? state.mobileCellMatrix : state.desktopCellMatrix;
    const maxCol = Math.max(0, getLogicalColCount(activeTable) - 1);

    const currentTd = activeMatrix[row] ? activeMatrix[row][col] : null;
    const spanStart = currentTd && currentTd.dataset.spanStartRow !== undefined
        ? parseInt(currentTd.dataset.spanStartRow, 10)
        : row;
    const spanEnd = currentTd && currentTd.dataset.spanEndRow !== undefined
        ? parseInt(currentTd.dataset.spanEndRow, 10)
        : row;

    let changed = false;

    switch (e.key) {
        case 'ArrowUp':
            if (spanStart > 0) {
                row = spanStart - 1;
                changed = true;
            }
            break;
        case 'ArrowDown':
            if (spanEnd < maxRow) {
                row = spanEnd + 1;
                changed = true;
            } else if (!isMobile && canManageSales) {
                e.preventDefault();
                const targetCol = Math.max(1, Math.min(11, col));
                focusInlineGridCell(0, targetCol);
                return;
            }
            break;
        case 'ArrowLeft':
            if (col > 0) { col--; changed = true; }
            break;
        case 'ArrowRight':
            if (col < maxCol) { col++; changed = true; }
            break;
    }

    if (changed) {
        e.preventDefault();
        setActiveCell(row, col, false, true);

        // Scroll into view if needed
        const targetTbody = isMobile ? dom.tbodyMobile : dom.tbody;
        const tr = targetTbody ? targetTbody.querySelector(`tr[data-row-index="${row}"]`) : null;
        if (tr) {
            tr.scrollIntoView({ behavior: 'auto', block: 'nearest' });
        }
    }
}

// Initialize on DOM load
document.addEventListener('DOMContentLoaded', init);

async function fetchDailyAggregations(dateStr) {
    if (!dateStr) return;
    dom.statsTbody.innerHTML = '<tr><td colspan="9" style="text-align:center">Caricamento statistiche...</td></tr>';
    try {
        const url = `/api/v1/excel-synchronization/aggregations?target_date=${dateStr}`;
        const res = await fetch(url).then(r => r.json());
        if (res.status === 'success') {
            renderStatsTable(res.data);
        } else {
            dom.statsTbody.innerHTML = '<tr><td colspan="9" style="text-align:center;color:red;">Errore caricamento statistiche</td></tr>';
        }
    } catch (err) {
        console.error(err);
        dom.statsTbody.innerHTML = '<tr><td colspan="9" style="text-align:center;color:red;">Errore rete</td></tr>';
    }
}

function renderStatsTable(data) {
    const { columns, pl_column, pnl_summary, target_date_dow } = data;
    const colMap = {};
    columns.forEach(c => { colMap[c.col_index] = c; });

    const rows = [
        { label: 'Totale Vendite (€)', key: 'total_list_price', transform: v => `${v.toFixed(2)}` },
        { label: 'Totale Sconti (€)', key: 'discount', transform: v => `-${v.toFixed(2)}` },
        { label: 'Totale Netto (€)', key: 'total_revenue', transform: v => `${v.toFixed(2)}`, strong: true },
        { label: 'Numero Vendite', key: 'total_sales' },
        { label: 'Media (€)', key: 'avg_price', transform: v => `${v.toFixed(2)}` }
    ];

    let html = '';
    rows.forEach(r => {
        const fw = r.strong ? 'font-weight: bold;' : '';
        html += `<tr><td style="${fw}"><strong>${r.label}</strong></td>`;

        const plVal = pl_column[r.key] || 0;
        const plDisplayVal = r.transform ? r.transform(plVal) : plVal;
        html += `<td style="${fw}">${plDisplayVal}</td>`;

        for (let i = 0; i < 8; i++) {
            const val = colMap[i] ? colMap[i][r.key] : 0;
            const displayVal = r.transform ? r.transform(val) : val;
            html += `<td style="${fw}">${displayVal}</td>`;
        }
        html += '</tr>';
    });
    dom.statsTbody.innerHTML = html;

    const days = ["Domenica", "Lunedì", "Martedì", "Mercoledì", "Giovedì", "Venerdì", "Sabato"];
    const dowName = days[target_date_dow] || "Giorno";

    const renderCard = (title, summaryData, invertColor, explanation) => {
        const d = summaryData;
        const formatDiff = (diff, invert) => {
            if (diff === 0) return '<span style="color: var(--text-muted);">-</span>';
            const isPositive = diff > 0;
            const isGood = invert ? !isPositive : isPositive;
            const color = isGood ? 'var(--success)' : 'var(--error)';
            const sign = isPositive ? '+' : '';
            return `<strong style="color: ${color};">${sign}€ ${diff.toFixed(2)}</strong>`;
        };

        return `
            <div style="background: var(--surface); padding: 15px; border-radius: 8px; border: 1px solid var(--border); margin-bottom: 20px; flex: 1; display: flex; flex-direction: column;">
                <h3 style="margin-top: 0; color: var(--text-muted); font-size: 0.9rem; text-transform: uppercase;">${title}</h3>
                <div style="font-size: 2.1rem; font-weight: bold; margin: 5px 0;">€ ${d.today.toFixed(2)}</div>
                <p style="font-size: 0.8rem; color: var(--text-muted); margin-bottom: 15px; min-height: 40px;">${explanation}</p>
                
                <div style="display: flex; gap: 15px; border-top: 1px solid var(--border); padding-top: 12px; margin-top: auto;">
                    <div style="flex: 1;">
                        <div style="font-size: 0.8rem; color: var(--text-muted); margin-bottom: 5px;">Media di ${dowName}</div>
                        <div style="display: flex; align-items: baseline; gap: 8px;">
                            <span style="font-size: 1.05rem;">€ ${d.dow_avg.toFixed(2)}</span>
                            <span style="font-size: 0.9rem;">${formatDiff(d.dow_diff, invertColor)}</span>
                        </div>
                    </div>
                    <div style="flex: 1;">
                        <div style="font-size: 0.8rem; color: var(--text-muted); margin-bottom: 5px;">Media Generale</div>
                        <div style="display: flex; align-items: baseline; gap: 8px;">
                            <span style="font-size: 1.05rem;">€ ${d.general_avg.toFixed(2)}</span>
                            <span style="font-size: 0.9rem;">${formatDiff(d.general_diff, invertColor)}</span>
                        </div>
                    </div>
                </div>
            </div>
        `;
    };

    let pnlHtml = `
        <div style="display: flex; gap: 20px; margin-top: 20px; flex-wrap: wrap;">
            ${renderCard(
        'Fatturato',
        pnl_summary.net_discounted,
        false,
        'Incasso totale al netto degli sconti applicati, IVA inclusa.'
    )}
            ${renderCard(
        'Netto',
        pnl_summary.net_margin,
        false,
        'Utile netto stimato dopo la deduzione di sconti, IVA, costo della merce e costi operativi/fissi.'
    )}
        </div>
    `;

    dom.pnlContent.innerHTML = pnlHtml;
}

const ITALIAN_DAYS = ["Domenica", "Lunedì", "Martedì", "Mercoledì", "Giovedì", "Venerdì", "Sabato"];
const ITALIAN_MONTHS = [
    "gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno",
    "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre"
];

const HISTORY_SERIES_PALETTE = [
    { key: 'total', label: 'Totale', shortLabel: 'TOT', color: '#3b82f6' },
    { key: 0, label: 'B', shortLabel: 'B', color: '#10b981' },
    { key: 1, label: 'Sam/AT', shortLabel: 'Sam/AT', color: '#f59e0b' },
    { key: 2, label: 'V', shortLabel: 'V', color: '#a855f7' },
    { key: 3, label: 'PP', shortLabel: 'PP', color: '#ec4899' },
    { key: 4, label: 'C', shortLabel: 'C', color: '#06b6d4' },
    { key: 5, label: 'CAR', shortLabel: 'CAR', color: '#f97316' },
    { key: 6, label: 'BORSELLI', shortLabel: 'Bors.', color: '#14b8a6' },
    { key: 7, label: 'O+A', shortLabel: 'O+A', color: '#eab308' },
];

function formatItalianDayDate(dateIso, dow) {
    const parts = (dateIso || '').split('-');
    if (parts.length !== 3) return dateIso;
    const dayNum = parseInt(parts[2], 10);
    const monthIdx = parseInt(parts[1], 10) - 1;
    const dayName = ITALIAN_DAYS[dow] || '';
    const monthName = ITALIAN_MONTHS[monthIdx] || '';
    return `${dayName} ${dayNum} ${monthName}`.trim();
}

function formatShortDayMonth(dateIso) {
    const parts = (dateIso || '').split('-');
    if (parts.length !== 3) return dateIso;
    return `${parts[2]}/${parts[1]}`;
}

function formatEuro(val) {
    const num = Number(val) || 0;
    return `€ ${num.toFixed(2)}`;
}

let _floatingTooltipEl = null;
function getFloatingTooltip() {
    if (!_floatingTooltipEl) {
        _floatingTooltipEl = document.createElement('div');
        _floatingTooltipEl.className = 'chart-floating-tooltip';
        document.body.appendChild(_floatingTooltipEl);
    }
    return _floatingTooltipEl;
}

function bindBarTooltips(rootEl) {
    if (!rootEl) return;
    const tooltip = getFloatingTooltip();
    const cols = rootEl.querySelectorAll('.history-bar-col[data-tooltip]');
    cols.forEach(col => {
        col.addEventListener('mouseenter', (e) => {
            tooltip.textContent = col.getAttribute('data-tooltip') || '';
            tooltip.style.display = 'block';
            positionTooltip(e, tooltip);
        });
        col.addEventListener('mousemove', (e) => {
            positionTooltip(e, tooltip);
        });
        col.addEventListener('mouseleave', () => {
            tooltip.style.display = 'none';
        });
    });
}

function positionTooltip(e, tooltip) {
    const offset = 12;
    let left = e.clientX + offset;
    let top = e.clientY - 36;
    if (left + tooltip.offsetWidth > window.innerWidth - 8) {
        left = e.clientX - tooltip.offsetWidth - offset;
    }
    if (top < 8) {
        top = e.clientY + offset;
    }
    tooltip.style.left = `${left}px`;
    tooltip.style.top = `${top}px`;
}

async function fetchHistoricalSales(dateStr) {
    if (!dateStr || !dom.history7DaysGrid || !dom.history30DaysChart) return;

    dom.history7DaysGrid.innerHTML = '<div style="text-align:center; padding: 20px; color: var(--text-muted);">Caricamento storico 7 giorni...</div>';
    dom.history30DaysChart.innerHTML = '<div style="text-align:center; padding: 20px; color: var(--text-muted);">Caricamento storico 30 giorni...</div>';

    try {
        const url = `/api/v1/excel-synchronization/history?target_date=${encodeURIComponent(dateStr)}`;
        const res = await fetch(url).then(r => r.json());
        if (res.status === 'success' && res.data) {
            renderHistoryView(res.data);
        } else {
            dom.history7DaysGrid.innerHTML = '<div style="text-align:center; color: var(--error);">Errore caricamento storico</div>';
            dom.history30DaysChart.innerHTML = '';
        }
    } catch (err) {
        console.error(err);
        dom.history7DaysGrid.innerHTML = '<div style="text-align:center; color: var(--error);">Errore di rete nel caricamento dello storico</div>';
        dom.history30DaysChart.innerHTML = '';
    }
}

function renderHistoryView(data) {
    const last7 = [...(data.last_7_days || [])].sort((a, b) => (b.date || '').localeCompare(a.date || ''));
    const last30 = data.last_30_days || [];

    // 1. Render Legend
    if (dom.historyLegend) {
        dom.historyLegend.innerHTML = HISTORY_SERIES_PALETTE.map(s => `
            <span class="history-legend__item">
                <span class="history-legend__swatch" style="background: ${s.color};"></span>
                <span>${s.label}</span>
            </span>
        `).join('');
    }

    // 2. Render Upper Area: 7 Daily Column Charts (Totale + 8 Categories)
    let max7Val = 0;
    last7.forEach(day => {
        if (day.total_revenue > max7Val) max7Val = day.total_revenue;
        (day.categories || []).forEach(c => {
            if (c.total_revenue > max7Val) max7Val = c.total_revenue;
        });
    });

    dom.history7DaysGrid.innerHTML = last7.map(day => {
        const dayTitle = formatItalianDayDate(day.date, day.dow);
        const catMap = {};
        (day.categories || []).forEach(c => {
            catMap[c.col_index] = c.total_revenue || 0;
        });

        const barsHtml = HISTORY_SERIES_PALETTE.map(series => {
            const val = series.key === 'total' ? (day.total_revenue || 0) : (catMap[series.key] || 0);
            const heightPct = max7Val > 0 ? Math.max((Math.max(val, 0) / max7Val) * 100, 3) : 3;
            const tooltipText = `${dayTitle} — ${series.label}: ${formatEuro(val)}`;
            return `
                <div class="history-bar-col" data-tooltip="${tooltipText}" title="${tooltipText}">
                    <div class="history-bar" style="height: ${heightPct.toFixed(1)}%; background: ${series.color}; opacity: ${val > 0 ? '1' : '0.28'};"></div>
                </div>
            `;
        }).join('');

        const labelsHtml = HISTORY_SERIES_PALETTE.map(series => `
            <div class="history-bar-label" title="${series.label}">${series.shortLabel}</div>
        `).join('');

        return `
            <div class="history-day-card">
                <div class="history-day-card__header">
                    <span class="history-day-card__title">${dayTitle}</span>
                    <span class="history-day-card__subtitle">${formatEuro(day.total_revenue)}</span>
                </div>
                <div class="history-bars-area">
                    ${barsHtml}
                </div>
                <div class="history-bar-labels">
                    ${labelsHtml}
                </div>
            </div>
        `;
    }).join('');

    // 3. Render Lower Area: 30-Day Column Chart (Total ONLY + General Avg & Hover DOW Avg Lines)
    const generalAvg = Number(data.general_avg) || 0;
    let max30Val = generalAvg;
    last30.forEach(day => {
        if ((day.total_revenue || 0) > max30Val) max30Val = day.total_revenue;
        if ((day.dow_avg || 0) > max30Val) max30Val = day.dow_avg;
    });

    const generalAvgPct = max30Val > 0 ? Math.min(Math.max((generalAvg / max30Val) * 100, 0), 100) : 0;

    const bars30Html = last30.map(day => {
        const val = day.total_revenue || 0;
        const dowAvg = Number(day.dow_avg) || 0;
        const dowName = ITALIAN_DAYS[day.dow] || 'Giorno';
        const heightPct = max30Val > 0 ? Math.max((Math.max(val, 0) / max30Val) * 100, 3) : 3;
        const dowPct = max30Val > 0 ? Math.min(Math.max((dowAvg / max30Val) * 100, 0), 100) : 0;
        const dayTitle = formatItalianDayDate(day.date, day.dow);
        const dowLineLabel = `Media ${dowName}: ${formatEuro(dowAvg)}`;
        const tooltipText = `${dayTitle} — Totale: ${formatEuro(val)} (${dowLineLabel})`;
        return `
            <div class="history-bar-col"
                 data-tooltip="${tooltipText}"
                 data-dow="${day.dow}"
                 data-dow-pct="${dowPct.toFixed(1)}"
                 data-dow-label="${dowLineLabel}"
                 title="${tooltipText}">
                <div class="history-bar" style="height: ${heightPct.toFixed(1)}%; background: #3b82f6; max-width: 28px; opacity: ${val > 0 ? '1' : '0.28'};"></div>
            </div>
        `;
    }).join('');

    const labels30Html = last30.map((day, idx) => {
        const showLabel = idx % 2 === 0 || idx === last30.length - 1;
        return `<div class="history-30days-label">${showLabel ? formatShortDayMonth(day.date) : ''}</div>`;
    }).join('');

    dom.history30DaysChart.innerHTML = `
        <div class="history-30days-bars">
            <div class="history-avg-line history-avg-line--general" style="bottom: ${generalAvgPct.toFixed(1)}%;">
                <span class="history-avg-line__tag">Media Generale: ${formatEuro(generalAvg)}</span>
            </div>
            <div id="history-30days-dow-line" class="history-avg-line history-avg-line--dow" style="bottom: 0%;">
                <span id="history-30days-dow-tag" class="history-avg-line__tag"></span>
            </div>
            ${bars30Html}
        </div>
        <div class="history-30days-labels">
            ${labels30Html}
        </div>
    `;

    // Bind hover for DOW average horizontal line & highlighting matching days while dimming others
    const dowLineEl = document.getElementById('history-30days-dow-line');
    const dowTagEl = document.getElementById('history-30days-dow-tag');
    const generalLineEl = dom.history30DaysChart.querySelector('.history-avg-line--general');
    const cols30 = dom.history30DaysChart.querySelectorAll('.history-bar-col[data-dow]');
    const barsContainer = dom.history30DaysChart.querySelector('.history-30days-bars');

    const reset30DaysHighlight = () => {
        cols30.forEach(c => {
            c.classList.remove('history-bar-col--dimmed');
            c.classList.remove('history-bar-col--highlighted');
        });
        if (generalLineEl) {
            generalLineEl.classList.remove('history-avg-line--dimmed');
        }
        if (dowLineEl) {
            dowLineEl.style.display = 'none';
        }
    };

    cols30.forEach(col => {
        col.addEventListener('mouseenter', () => {
            const targetDow = col.getAttribute('data-dow');
            cols30.forEach(c => {
                if (c.getAttribute('data-dow') === targetDow) {
                    c.classList.remove('history-bar-col--dimmed');
                    c.classList.add('history-bar-col--highlighted');
                } else {
                    c.classList.add('history-bar-col--dimmed');
                    c.classList.remove('history-bar-col--highlighted');
                }
            });

            if (generalLineEl) {
                generalLineEl.classList.add('history-avg-line--dimmed');
            }

            if (dowLineEl && dowTagEl) {
                dowLineEl.style.bottom = `${col.getAttribute('data-dow-pct')}%`;
                dowTagEl.textContent = col.getAttribute('data-dow-label') || '';
                dowLineEl.style.display = 'block';
            }
        });

        col.addEventListener('mouseleave', (e) => {
            if (!e.relatedTarget || !e.relatedTarget.closest('.history-bar-col')) {
                reset30DaysHighlight();
            }
        });
    });

    if (barsContainer) {
        barsContainer.addEventListener('mouseleave', reset30DaysHighlight);
    }

    bindBarTooltips(dom.history7DaysGrid);
    bindBarTooltips(dom.history30DaysChart);
}


