/**
 * api.js
 * Centralized HTTP client for all LTDB API endpoints.
 * All functions are async and throw Error with the server's detail message on failure.
 */

const API_BASE = '/api/v1';

function _sanitizeDetail(detail) {
    if (detail && typeof detail === 'object') {
        if (typeof detail.message === 'string' && detail.message.trim()) {
            return _sanitizeDetail(detail.message);
        }
        return "Si è verificato un errore imprevisto durante l'elaborazione.";
    }
    if (!detail || typeof detail !== 'string') {
        return "Si è verificato un errore imprevisto durante l'elaborazione.";
    }
    const lower = detail.toLowerCase();
    if (
        detail.includes('[SQL:') ||
        lower.includes('sqlite3') ||
        lower.includes('operationalerror') ||
        lower.includes('integrityerror') ||
        lower.includes('traceback') ||
        lower.includes('syntax error') ||
        lower.includes('parameters:')
    ) {
        if (lower.includes('unique constraint') || lower.includes('duplicate')) {
            return "Impossibile completare l'operazione: esiste già un elemento con questo codice o identificativo.";
        }
        if (lower.includes('foreign key')) {
            return "Impossibile completare l'operazione: l'elemento è collegato ad altri record a magazzino o vendite.";
        }
        return "Si è verificato un errore durante l'accesso al database. Riprova più tardi.";
    }
    return detail;
}

async function _handleResponse(res) {
    if (res.status === 401 && window.location.pathname !== '/login') {
        window.location.replace('/login?next=' + encodeURIComponent(window.location.pathname));
    }
    if (!res.ok) {
        let detail = `HTTP ${res.status}`;
        let detailObj = null;
        try {
            const body = await res.json();
            if (body && body.detail !== undefined) {
                detail = body.detail;
                if (body.detail && typeof body.detail === 'object') {
                    detailObj = body.detail;
                }
            }
        } catch { /* ignore parse error, use default */ }
        const err = new Error(_sanitizeDetail(detail));
        err.status = res.status;
        if (detailObj) {
            err.detailData = detailObj;
        }
        throw err;
    }
    const ct = res.headers.get('Content-Type') || '';
    if (ct.includes('application/json')) return res.json();
    return res.text();
}

// --- Data Ingestion ---

export async function extractDDT(filePath, brandId) {
    const res = await fetch(`${API_BASE}/ingestion/extract`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ file_path: filePath, brand_id: brandId }),
    });
    return _handleResponse(res);
}

export async function ingestSingleItem(payload) {
    const res = await fetch(`${API_BASE}/ingestion/single-item`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    return _handleResponse(res);
}

export async function pollJobStatus(jobId) {
    const res = await fetch(`${API_BASE}/ingestion/extract/${encodeURIComponent(jobId)}`);
    return _handleResponse(res);
}

export async function submitRevisions(jobId, operations) {
    const res = await fetch(`${API_BASE}/ingestion/staging/${encodeURIComponent(jobId)}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ operations }),
    });
    return _handleResponse(res);
}

export async function confirmIngestion(jobId) {
    const res = await fetch(`${API_BASE}/ingestion/confirm/${encodeURIComponent(jobId)}`, {
        method: 'POST',
    });
    return _handleResponse(res);
}

export async function retryPhoto(jobId, itemId, userFeedback = null, newUrl = null) {
    const res = await fetch(`${API_BASE}/ingestion/photo-retry/${encodeURIComponent(jobId)}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ item_id: itemId, user_feedback: userFeedback, new_url: newUrl }),
    });
    return _handleResponse(res);
}

const _photoCacheBusters = {};

export function invalidatePhotoCache(photoId) {
    if (!photoId) return;
    let id = photoId;
    if (typeof id === 'string' && id.includes('/ingestion/photos/')) {
        const parts = id.split('/ingestion/photos/');
        id = parts[1].split('?')[0];
    }
    _photoCacheBusters[id] = Date.now();
}

export function getPhotoUrl(photoId) {
    if (!photoId) return '';
    let id = photoId;
    if (typeof id === 'string' && id.includes('/ingestion/photos/')) {
        const parts = id.split('/ingestion/photos/');
        id = parts[1].split('?')[0];
    }
    const base = `${API_BASE}/ingestion/photos/${encodeURIComponent(id)}`;
    const ts = _photoCacheBusters[id];
    return ts ? `${base}?t=${ts}` : base;
}

export async function uploadStagingPhoto(jobId, itemId, fileOrBlob) {
    const res = await fetch(`${API_BASE}/ingestion/staging/${encodeURIComponent(jobId)}/photo-upload/${encodeURIComponent(itemId)}`, {
        method: 'POST',
        headers: { 'Content-Type': fileOrBlob.type || 'image/jpeg' },
        body: fileOrBlob,
    });
    return _handleResponse(res);
}

export async function uploadCatalogPhoto(blueprintId, fileOrBlob, color = '') {
    const url = `${API_BASE}/catalog/${encodeURIComponent(blueprintId)}/photo/upload${color ? `?color=${encodeURIComponent(color)}` : ''}`;
    const res = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': fileOrBlob.type || 'image/jpeg' },
        body: fileOrBlob,
    });
    return _handleResponse(res);
}

export async function setCatalogPhotoUrl(blueprintId, photoUrl, color = '') {
    const res = await fetch(`${API_BASE}/catalog/${encodeURIComponent(blueprintId)}/photo/url`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ photo_url: photoUrl, color: color || null }),
    });
    return _handleResponse(res);
}

export async function searchCatalogPhoto(blueprintId, color = '', feedback = null) {
    const res = await fetch(`${API_BASE}/catalog/${encodeURIComponent(blueprintId)}/photo/search`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ color: color || null, feedback: feedback || null }),
    });
    return _handleResponse(res);
}

// --- Catalog ---

export async function getCatalogItems(limit = 50, offset = 0, inStockOnly = false, sortBy = 'date', sortDir = 'desc', options = {}) {
    const res = await fetch(`${API_BASE}/catalog/items?limit=${limit}&offset=${offset}&in_stock_only=${inStockOnly}&sort_by=${encodeURIComponent(sortBy)}&sort_dir=${encodeURIComponent(sortDir)}`, {
        signal: options.signal,
    });
    return _handleResponse(res);
}

export async function catalogSearch(query, inStockOnly = false, page = 1, pageSize = 50, sortBy = 'date', sortDir = 'desc', options = {}) {
    const res = await fetch(`${API_BASE}/catalog/search`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            query,
            in_stock_only: inStockOnly,
            page,
            page_size: pageSize,
            sort_by: sortBy,
            sort_dir: sortDir,
        }),
        signal: options.signal,
    });
    return _handleResponse(res);
}

export async function semanticSearch(query, inStockOnly = false, page = 1, pageSize = 50, sortBy = 'date', sortDir = 'desc') {
    return catalogSearch(query, inStockOnly, page, pageSize, sortBy, sortDir);
}

export async function getBrands() {
    const res = await fetch(`${API_BASE}/catalog/brands`);
    return _handleResponse(res);
}

export async function getBrandsDetailed() {
    const res = await fetch(`${API_BASE}/catalog/brands/details`);
    return _handleResponse(res);
}

export async function createBrand(payload) {
    const res = await fetch(`${API_BASE}/catalog/brands`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    return _handleResponse(res);
}

export async function updateBrand(brandId, payload) {
    const res = await fetch(`${API_BASE}/catalog/brands/${encodeURIComponent(brandId)}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    return _handleResponse(res);
}

export async function deleteBrand(brandId) {
    const res = await fetch(`${API_BASE}/catalog/brands/${encodeURIComponent(brandId)}`, {
        method: 'DELETE',
    });
    return _handleResponse(res);
}

export async function getCategoriesDetailed() {
    const res = await fetch(`${API_BASE}/catalog/categories`);
    return _handleResponse(res);
}

export async function createCategory(payload) {
    const res = await fetch(`${API_BASE}/catalog/categories`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    return _handleResponse(res);
}

export async function updateCategory(categoryId, payload) {
    const res = await fetch(`${API_BASE}/catalog/categories/${encodeURIComponent(categoryId)}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    return _handleResponse(res);
}

export async function deleteCategory(categoryId) {
    const res = await fetch(`${API_BASE}/catalog/categories/${encodeURIComponent(categoryId)}`, {
        method: 'DELETE',
    });
    return _handleResponse(res);
}

export async function getBrandCategories(brandId) {
    const res = await fetch(`${API_BASE}/catalog/categories/${encodeURIComponent(brandId)}`);
    return _handleResponse(res);
}

export async function patchCatalogItem(blueprintId, fields) {
    const res = await fetch(`${API_BASE}/catalog/${encodeURIComponent(blueprintId)}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(fields),
    });
    return _handleResponse(res);
}

export async function deleteCatalogItem(blueprintId, color = null) {
    let url = `${API_BASE}/catalog/${encodeURIComponent(blueprintId)}`;
    if (color) {
        url += `?color=${encodeURIComponent(color)}`;
    }
    const res = await fetch(url, {
        method: 'DELETE',
    });
    return _handleResponse(res);
}



// --- Excel Synchronization ---

export async function getPendingSales(targetDate = null) {
    let url = `${API_BASE}/excel-synchronization/pending-sales`;
    if (targetDate) url += `?target_date=${encodeURIComponent(targetDate)}`;
    const res = await fetch(url);
    return _handleResponse(res);
}

export async function getReconciliationCandidates(searchCode, isExchange = false) {
    const res = await fetch(`${API_BASE}/excel-synchronization/reconciliation-candidates?search_code=${encodeURIComponent(searchCode)}&is_exchange=${isExchange}`);
    return _handleResponse(res);
}

export async function reconcileSale(saleId, articleId) {
    const res = await fetch(`${API_BASE}/excel-synchronization/reconcile/${encodeURIComponent(saleId)}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ article_id: articleId }),
    });
    return _handleResponse(res);
}

export async function pollExcelRows() {
    const res = await fetch(`${API_BASE}/excel-synchronization/poll-rows`, {
        method: 'POST',
    });
    return _handleResponse(res);
}

export async function getExcelSyncStatus() {
    const res = await fetch(`${API_BASE}/excel-synchronization/status`);
    return _handleResponse(res);
}

export async function forceExcelSync() {
    const res = await fetch(`${API_BASE}/excel-synchronization/force-sync`, {
        method: 'POST',
    });
    return _handleResponse(res);
}

// --- Settings ---

export async function getSettings() {
    const res = await fetch(`${API_BASE}/settings`);
    return _handleResponse(res);
}

export async function updateSettings(payload) {
    const res = await fetch(`${API_BASE}/settings`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    return _handleResponse(res);
}

export async function getExcelSettings() {
    const res = await fetch(`${API_BASE}/settings/excel`);
    return _handleResponse(res);
}

export async function updateExcelSettings(payload) {
    const res = await fetch(`${API_BASE}/settings/excel`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    return _handleResponse(res);
}

// --- Blueprint Revision & Heuristic Reconciliation ---

export async function getBlueprintRevisionContext(blueprintId, relatedIds = []) {
    let url = `${API_BASE}/brands/blueprint-revision/${encodeURIComponent(blueprintId)}/context`;
    if (Array.isArray(relatedIds) && relatedIds.length > 0) {
        url += `?related_ids=${encodeURIComponent(relatedIds.join(','))}`;
    }
    const res = await fetch(url);
    return _handleResponse(res);
}

export async function getWarehouseAnomalies(brandId = null) {
    let url = `${API_BASE}/brands/blueprint-revision/anomalies`;
    if (brandId) {
        url += `?brand_id=${encodeURIComponent(brandId)}`;
    }
    const res = await fetch(url);
    return _handleResponse(res);
}

export async function prepareManualBlueprintSplit(payload) {
    const res = await fetch(`${API_BASE}/brands/blueprint-revision/prepare-manual-split`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    return _handleResponse(res);
}

export async function deduceBlueprintRule(payload) {
    const res = await fetch(`${API_BASE}/brands/blueprint-revision/deduce-rule`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    return _handleResponse(res);
}

export async function prepareBlueprintStagingPlan(jobId) {
    const res = await fetch(`${API_BASE}/brands/blueprint-revision/${encodeURIComponent(jobId)}/prepare-staging`, {
        method: 'POST',
    });
    return _handleResponse(res);
}

export async function getBlueprintRevisionJob(jobId) {
    const res = await fetch(`${API_BASE}/brands/blueprint-revision/${encodeURIComponent(jobId)}`);
    return _handleResponse(res);
}

export async function updateBlueprintReconciliationPlan(jobId, payload) {
    const res = await fetch(`${API_BASE}/brands/blueprint-revision/${encodeURIComponent(jobId)}/plan`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    return _handleResponse(res);
}

export async function commitBlueprintReconciliationPlan(jobId) {
    const res = await fetch(`${API_BASE}/brands/blueprint-revision/${encodeURIComponent(jobId)}/commit`, {
        method: 'POST',
    });
    return _handleResponse(res);
}

export async function uploadBlueprintRevisionPhoto(jobId, targetBpId, color, file) {
    const colorParam = color ? `&color=${encodeURIComponent(color)}` : '';
    const res = await fetch(`${API_BASE}/brands/blueprint-revision/${encodeURIComponent(jobId)}/photo-upload?target_blueprint_id=${encodeURIComponent(targetBpId)}${colorParam}`, {
        method: 'POST',
        headers: { 'Content-Type': file.type || 'image/jpeg' },
        body: file,
    });
    return _handleResponse(res);
}

export async function retryBlueprintRevisionPhoto(jobId, payload) {
    const res = await fetch(`${API_BASE}/brands/blueprint-revision/${encodeURIComponent(jobId)}/photo-retry`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    return _handleResponse(res);
}

export async function closeWarehouseAnomaly(blueprintId) {
    const res = await fetch(`${API_BASE}/brands/blueprint-revision/anomalies/${encodeURIComponent(blueprintId)}/close`, {
        method: 'POST',
    });
    return _handleResponse(res);
}

// --- CRM Customers & Loyalty ---

export async function getCustomers({ q = '', status = '', birthdayThisWeek = false, signal } = {}) {
    const params = new URLSearchParams();
    if (q && q.trim()) params.set('q', q.trim());
    if (status) params.set('status', status);
    if (birthdayThisWeek) params.set('birthday_this_week', 'true');

    const qs = params.toString();
    const url = `${API_BASE}/customers${qs ? `?${qs}` : ''}`;
    const res = await fetch(url, { signal });
    return _handleResponse(res);
}

export async function getCustomerDetail(customerId) {
    const res = await fetch(`${API_BASE}/customers/${encodeURIComponent(customerId)}`);
    return _handleResponse(res);
}

export async function startCustomerOnboarding(phoneNumber) {
    const res = await fetch(`${API_BASE}/customers/onboarding`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ phone_number: phoneNumber }),
    });
    return _handleResponse(res);
}

export async function resendCustomerWhatsapp(customerId) {
    const res = await fetch(`${API_BASE}/customers/${encodeURIComponent(customerId)}/resend-whatsapp`, {
        method: 'POST',
    });
    return _handleResponse(res);
}

export async function mockCompleteCustomerOnboarding(customerId, payload) {
    const res = await fetch(`${API_BASE}/customers/${encodeURIComponent(customerId)}/mock-complete-onboarding`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    return _handleResponse(res);
}

export async function mockWhatsappTap(customerId, buttonPayload) {
    const res = await fetch(`${API_BASE}/customers/${encodeURIComponent(customerId)}/mock-whatsapp-tap`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ button_payload: buttonPayload }),
    });
    return _handleResponse(res);
}

export async function getMockCustomerOutbox(customerId) {
    const res = await fetch(`${API_BASE}/customers/${encodeURIComponent(customerId)}/mock-outbox`);
    return _handleResponse(res);
}

export async function createTransaction(payload) {
    const res = await fetch(`${API_BASE}/transactions`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    return _handleResponse(res);
}

export async function getTransaction(transactionId) {
    const res = await fetch(`${API_BASE}/transactions/${encodeURIComponent(transactionId)}`);
    return _handleResponse(res);
}

export async function createTransactionFromExcelSales(payload) {
    const res = await fetch(`${API_BASE}/transactions/from-excel-sales`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    return _handleResponse(res);
}

export async function updateTransaction(transactionId, payload) {
    const res = await fetch(`${API_BASE}/transactions/${encodeURIComponent(transactionId)}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    return _handleResponse(res);
}

export async function closeTransaction(transactionId) {
    const res = await fetch(`${API_BASE}/transactions/${encodeURIComponent(transactionId)}/close`, {
        method: 'POST',
    });
    return _handleResponse(res);
}

export async function unlinkTransactionCustomer(transactionId) {
    const res = await fetch(`${API_BASE}/transactions/${encodeURIComponent(transactionId)}/unlink-customer`, {
        method: 'POST',
    });
    return _handleResponse(res);
}

export async function detachTransactionItem(transactionId, saleId) {
    const res = await fetch(
        `${API_BASE}/transactions/${encodeURIComponent(transactionId)}/items/${encodeURIComponent(saleId)}/detach`,
        {
            method: 'POST',
        }
    );
    return _handleResponse(res);
}

export async function updateExcelSale(saleId, payload) {
    const res = await fetch(
        `${API_BASE}/excel-synchronization/sales/${encodeURIComponent(saleId)}`,
        {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
        }
    );
    return _handleResponse(res);
}

export async function updateCustomer(customerId, payload) {
    const res = await fetch(`${API_BASE}/customers/${encodeURIComponent(customerId)}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    return _handleResponse(res);
}

export async function adjustCustomerPoints(customerId, pointsDelta, sendNotification = false) {
    const res = await fetch(`${API_BASE}/customers/${encodeURIComponent(customerId)}/points-adjustment`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            points_delta: pointsDelta,
            send_notification: Boolean(sendNotification),
        }),
    });
    return _handleResponse(res);
}

export async function anonymizeCustomer(customerId) {
    const res = await fetch(`${API_BASE}/customers/${encodeURIComponent(customerId)}/anonymize`, {
        method: 'POST',
    });
    return _handleResponse(res);
}

export async function deleteCustomerPermanently(customerId) {
    const res = await fetch(`${API_BASE}/customers/${encodeURIComponent(customerId)}`, {
        method: 'DELETE',
    });
    return _handleResponse(res);
}

export async function mergeCustomers(sourceCustomerId, targetCustomerId) {
    const res = await fetch(`${API_BASE}/customers/merge`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            source_customer_id: sourceCustomerId,
            target_customer_id: targetCustomerId,
        }),
    });
    return _handleResponse(res);
}

export async function getLoyaltySettings() {
    const res = await fetch(`${API_BASE}/settings/loyalty`);
    return _handleResponse(res);
}

export async function updateLoyaltySettings(payload) {
    const res = await fetch(`${API_BASE}/settings/loyalty`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    return _handleResponse(res);
}




