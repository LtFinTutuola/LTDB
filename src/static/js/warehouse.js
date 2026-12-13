import * as api from './api.js';
import { setupBarcodeScanner } from './barcode_scanner.js';
import { requestPhotoUpload } from './photo_upload_helper.js';
import { openImageModal } from './image_modal.js';
import {
    openBlueprintRevision,
    refreshWarehouseAnomaliesBadge,
    openWarehouseAnomaliesModal,
    getWarehouseAnomaliesCount,
    ANOMALY_BLOCKED_MESSAGE,
} from './blueprint_revision.js';

let _controlsBound = false;
let _initialUrlQueryApplied = false;
let _editingItem = null;
let _deletingItem = null;
let _isDeletingArticle = false;
let _currentMobileArticle = null;
let _currentPage = 1;
const _pageSize = 50;
let _totalItems = 0;
let _totalBlueprints = 0;
let _totalPages = 1;
let _activeSearchQuery = '';
let _currentWarehouseRequestId = 0;
let _warehouseAbortController = null;
let _emptyInputDebounceTimer = null;

function _getCurrentSort() {
    const sortSelect = document.getElementById('warehouse-sort-select');
    if (!sortSelect) return { sortBy: 'date', sortDir: 'desc' };
    const [sortBy, sortDir] = (sortSelect.value || 'date:desc').split(':');
    return { sortBy: sortBy || 'date', sortDir: sortDir || 'desc' };
}

export async function initWarehouse() {
    if (!_controlsBound) {
        _bindSearchControls();
        _bindArticleModals();
        const anomaliesBtn = document.getElementById('btn-warehouse-anomalies');
        if (anomaliesBtn) {
            anomaliesBtn.addEventListener('click', () => {
                openWarehouseAnomaliesModal(_refreshWarehouseView);
            });
        }
        _controlsBound = true;
    }

    if (!_initialUrlQueryApplied) {
        _initialUrlQueryApplied = true;
        const urlParams = new URLSearchParams(window.location.search);
        const initialQuery = (urlParams.get('q') || '').trim();
        if (initialQuery) {
            const searchInput = document.getElementById('warehouse-search-input');
            const clearBtn = document.getElementById('warehouse-search-clear');
            const stockToggle = document.getElementById('warehouse-stock-toggle');
            if (searchInput) {
                searchInput.value = initialQuery;
            }
            if (clearBtn) {
                clearBtn.style.display = 'inline-flex';
            }
            if (stockToggle) {
                stockToggle.checked = false;
            }
        }
    }

    await _refreshWarehouseView();
}

async function _refreshWarehouseView() {
    const searchInput = document.getElementById('warehouse-search-input');
    const stockToggle = document.getElementById('warehouse-stock-toggle');
    const query = searchInput ? searchInput.value.trim() : '';
    const inStockOnly = stockToggle ? Boolean(stockToggle.checked) : false;

    if (query) {
        await executeWarehouseSearch();
    } else {
        await fetchLatestItems(inStockOnly, _currentPage);
    }
    await refreshWarehouseAnomaliesBadge();
}

function _esc(str) {
    if (typeof str !== 'string') return '';
    return str.replace(/[&<>"']/g, m => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;',
        '"': '&quot;', "'": '&#39;'
    })[m]);
}

function _showToast(message, type = 'success') {
    const toast = document.createElement('div');
    toast.style.position = 'fixed';
    toast.style.top = '16px';
    toast.style.left = '50%';
    toast.style.transform = 'translateX(-50%)';
    toast.style.maxWidth = 'calc(100vw - 32px)';
    toast.style.padding = '12px 20px';
    toast.style.borderRadius = 'var(--radius-sm)';
    toast.style.background = type === 'error' ? 'var(--error)' : 'var(--bg-elevated)';
    toast.style.color = '#fff';
    toast.style.border = type === 'error' ? '1px solid var(--error)' : '1px solid var(--border-color)';
    toast.style.boxShadow = '0 8px 16px rgba(0,0,0,0.3)';
    toast.style.zIndex = '13000';
    toast.style.pointerEvents = 'none';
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

function _extractBaseArticleName(item) {
    const rawName = item.article_name || '';
    const color = item.colors && item.colors.length > 0 ? item.colors[0] : null;
    if (color && color.toLowerCase() !== 'unknown') {
        const suffix = ` - ${color}`;
        if (rawName.toLowerCase().endsWith(suffix.toLowerCase())) {
            return rawName.slice(0, rawName.length - suffix.length).trim();
        }
    }
    return rawName;
}

function _renderResults(items, container, emptyMessage = 'Nessun articolo presente a magazzino.') {
    container.innerHTML = '';

    if (!items || items.length === 0) {
        container.innerHTML = `
            <div class="pim-empty-state" style="padding: 48px 20px;">
                <span class="material-symbols-rounded">inventory_2</span>
                <p>${emptyMessage}</p>
            </div>
        `;
        return;
    }

    const table = document.createElement('table');
    table.className = 'warehouse-table';
    table.innerHTML = `
        <thead>
            <tr>
                <th style="width: 68px;">Foto</th>
                <th>Articolo</th>
                <th style="width: 140px;">Brand</th>
                <th style="width: 180px;">Categoria</th>
                <th style="width: 165px;">Codici</th>
                <th>Tag &amp; Materiali</th>
                <th style="width: 135px;">Giacenza</th>
                <th style="width: 90px; text-align: right;">Azioni</th>
            </tr>
        </thead>
        <tbody></tbody>
    `;

    const tbody = table.querySelector('tbody');

    items.forEach(item => {
        const tr = document.createElement('tr');
        tr.className = 'warehouse-row';
        if (item.blueprint_id) tr.dataset.blueprintId = item.blueprint_id;
        const colorVal = item.colors && item.colors.length > 0 ? item.colors[0] : '';
        if (colorVal) tr.dataset.color = colorVal;

        const stockLabel = item.stock > 0 ? `Disponibile (${item.stock})` : 'Esaurito';
        const stockClass = item.stock > 5 ? 'available' : (item.stock > 0 ? 'low' : 'zero');

        const hasPhoto = Boolean(item.photo_id);
        const photoUrl = hasPhoto ? api.getPhotoUrl(item.photo_id) : '';
        const photoHtml = hasPhoto
            ? `<img src="${photoUrl}" alt=""
                   onerror="this.parentElement.classList.remove('warehouse-row__photo--zoomable'); this.parentElement.innerHTML='<span class=\\"warehouse-row__photo-placeholder\\">🖼</span>'">`
            : `<span class="warehouse-row__photo-placeholder">🖼</span>`;

        // Category & Subcategory formatting
        let categoryHtml = `<span style="color: var(--text-muted); font-style: italic;">-</span>`;
        if (item.category_name && item.sub_category_name) {
            categoryHtml = `
                <div style="font-weight: 500; color: var(--text-primary);">${_esc(item.category_name)}</div>
                <div style="font-size: 11px; color: var(--text-muted); margin-top: 2px;">↳ ${_esc(item.sub_category_name)}</div>
            `;
        } else if (item.category_name) {
            categoryHtml = `<div style="font-weight: 500; color: var(--text-primary);">${_esc(item.category_name)}</div>`;
        } else if (item.sub_category_name) {
            categoryHtml = `<div style="font-weight: 500; color: var(--text-primary);">${_esc(item.sub_category_name)}</div>`;
        }

        // Codes formatting
        const codeParts = [];
        if (item.vendor_code) {
            codeParts.push(`<div class="warehouse-row__code" title="Codice Fornitore"><span style="color: var(--text-muted);">Cod:</span> ${_esc(item.vendor_code)}</div>`);
        }
        const barcodeDisplayHtml = _buildBarcodeDisplayHtml(item);
        if (barcodeDisplayHtml) {
            codeParts.push(
                `<div class="warehouse-row__code"><span style="color: var(--text-muted);">EAN:</span>${barcodeDisplayHtml}</div>`
            );
        }
        const codesHtml = codeParts.length > 0
            ? codeParts.join('')
            : `<span style="color: var(--text-muted); font-style: italic;">-</span>`;

        // Tags & Materials chips
        const combinedChips = [...(item.tags || []), ...(item.materials || [])];
        let chipsHtml = `<span style="color: var(--text-muted); font-style: italic;">-</span>`;
        if (combinedChips.length > 0) {
            const visibleChips = combinedChips.slice(0, 3)
                .map(c => `<span class="mini-chip">${_esc(c)}</span>`)
                .join('');
            const moreBadge = combinedChips.length > 3
                ? `<span class="mini-chip mini-chip--more">+${combinedChips.length - 3}</span>`
                : '';
            chipsHtml = `<div class="tags-list">${visibleChips}${moreBadge}</div>`;
        }

        let catText = item.category_name || '';
        if (item.sub_category_name) {
            catText = catText ? `${catText} ↳ ${item.sub_category_name}` : item.sub_category_name;
        }

        tr.innerHTML = `
            <td class="warehouse-row__cell--photo">
                <div class="warehouse-row__photo ${hasPhoto ? 'warehouse-row__photo--zoomable' : ''}">
                    ${photoHtml}
                </div>
            </td>
            <td class="warehouse-row__cell--info">
                <div class="warehouse-row__mobile-meta-top">
                    <span class="warehouse-row__mobile-brand">${_esc(item.brand_name || '')}</span>
                    ${catText ? `<span class="warehouse-row__mobile-cat-divider">•</span><span class="warehouse-row__mobile-category">${_esc(catText)}</span>` : ''}
                </div>
                <div class="warehouse-row__title" title="${_esc(item.article_name)}">${_esc(item.article_name)}</div>
                ${item.description ? `<div class="warehouse-row__desc warehouse-desktop-only" title="${_esc(item.description)}">${_esc(item.description)}</div>` : ''}
                <div class="warehouse-row__mobile-meta-bottom">
                    <span class="stock-badge stock-badge--${stockClass}">${stockLabel}</span>
                </div>
            </td>
            <td class="warehouse-desktop-only">
                <span style="color: var(--accent); font-weight: 500;">${_esc(item.brand_name)}</span>
            </td>
            <td class="warehouse-desktop-only">${categoryHtml}</td>
            <td class="warehouse-desktop-only">${codesHtml}</td>
            <td class="warehouse-desktop-only">${chipsHtml}</td>
            <td class="warehouse-desktop-only">
                <span class="stock-badge stock-badge--${stockClass}">${stockLabel}</span>
            </td>
            <td class="warehouse-desktop-only" style="text-align: right;">
                <div class="action-buttons" style="justify-content: flex-end;">
                    <button type="button" class="action-btn btn-edit-article" title="Modifica Articolo">
                        <span class="material-symbols-rounded" style="font-size: 18px;">edit</span>
                    </button>
                    <button type="button" class="action-btn action-btn--delete btn-delete-article" title="Elimina Articolo">
                        <span class="material-symbols-rounded" style="font-size: 18px;">delete</span>
                    </button>
                </div>
            </td>
        `;

        // Photo click -> fullscreen image (all screen sizes; stop propagation so row doesn't open detail panel)
        const photoEl = tr.querySelector('.warehouse-row__photo');
        if (photoEl && hasPhoto) {
            photoEl.addEventListener('click', (e) => {
                e.stopPropagation();
                openImageModal(photoUrl, item.article_name);
            });
        }

        // Edit button click -> edit modal
        const editBtn = tr.querySelector('.btn-edit-article');
        if (editBtn) {
            editBtn.addEventListener('click', (e) => {
                e.stopPropagation();
                openEditArticleModal(item);
            });
        }

        // Delete button click -> delete modal
        const deleteBtn = tr.querySelector('.btn-delete-article');
        if (deleteBtn) {
            deleteBtn.addEventListener('click', (e) => {
                e.stopPropagation();
                openDeleteArticleModal(item);
            });
        }

        // Row click -> mobile navigation panel or fullscreen article detail
        tr.addEventListener('click', () => {
            if (window.innerWidth <= 768) {
                openArticleMobilePanel(item);
            } else {
                showArticleFullscreen(item);
            }
        });

        tbody.appendChild(tr);
    });

    container.appendChild(table);
}

async function fetchLatestItems(inStockOnly = false, page = 1) {
    const searchInput = document.getElementById('warehouse-search-input');
    const currentQuery = searchInput ? searchInput.value.trim() : '';
    // If user has a query in the search input, do not fetch or render generic items
    if (currentQuery) {
        return;
    }

    // Cancel any previous in-flight warehouse fetch/search
    if (_warehouseAbortController) {
        _warehouseAbortController.abort();
    }
    _warehouseAbortController = new AbortController();
    const requestId = ++_currentWarehouseRequestId;

    _currentPage = Math.max(1, page);
    _activeSearchQuery = '';
    const container = document.getElementById('catalog-results');
    if (!container) return;

    // Immediately show loading placeholder so UI is never perceived as frozen
    container.innerHTML = `
        <div class="pim-loading-state" style="padding: 50px 20px;">
            <div class="pim-loading-spinner"></div>
            <div style="font-size: 15px; color: var(--text-primary); margin-top: 4px;">Caricamento magazzino in corso...</div>
            <div style="font-size: 12px; color: var(--text-muted);">Recupero articoli e giacenze</div>
        </div>
    `;

    // Hide relevance option when not searching
    const relOpt = document.getElementById('warehouse-sort-opt-relevance');
    if (relOpt) relOpt.style.display = 'none';

    try {
        const offset = (_currentPage - 1) * _pageSize;
        const { sortBy, sortDir } = _getCurrentSort();
        const data = await api.getCatalogItems(_pageSize, offset, inStockOnly, sortBy, sortDir, { signal: _warehouseAbortController.signal });

        // Stale response guard: discard if another request started or if user has since typed a query
        if (requestId !== _currentWarehouseRequestId) return;
        const inputAfter = document.getElementById('warehouse-search-input');
        if (inputAfter && inputAfter.value.trim().length > 0) return;
        if (_activeSearchQuery) return;

        let items = data.results || [];
        _totalItems = typeof data.total_items === 'number' ? data.total_items : (typeof data.total_blueprints === 'number' ? data.total_blueprints : items.length);
        _totalBlueprints = typeof data.total_blueprints === 'number' ? data.total_blueprints : 0;
        _totalPages = Math.max(1, Math.ceil(_totalItems / _pageSize));

        if (_currentPage > _totalPages && _totalItems > 0) {
            _currentPage = _totalPages;
            return await fetchLatestItems(inStockOnly, _currentPage);
        }

        _renderResults(
            items,
            container,
            inStockOnly ? 'Nessun articolo con giacenza disponibile.' : 'Nessun articolo presente a magazzino.'
        );

        _renderPagination(container, inStockOnly);
    } catch (e) {
        if (e.name === 'AbortError') return;
        if (requestId !== _currentWarehouseRequestId) return;
        console.error('fetchLatestItems error:', e);
        container.innerHTML = '<div style="text-align: center; padding: 40px; color: var(--error);">Errore nel caricamento del magazzino.</div>';
    }
}

function _renderPagination(container, inStockOnly) {
    if (!container) return;

    // Clean up any existing pagination elements
    container.querySelectorAll('.warehouse-pagination').forEach(el => el.remove());
    document.querySelectorAll('.warehouse-pagination').forEach(el => el.remove());

    if (_totalItems <= 0) return;

    const paginationEl = document.createElement('div');
    paginationEl.id = 'warehouse-pagination';
    paginationEl.className = 'warehouse-pagination';

    const startItem = (_currentPage - 1) * _pageSize + 1;
    const endItem = Math.min(_currentPage * _pageSize, _totalItems);

    const bpInfo = _totalBlueprints > 0 && _totalBlueprints !== _totalItems 
        ? ` (${_totalBlueprints} modelli)` 
        : '';

    let html = `
        <div class="warehouse-pagination__info">
            Mostrando <strong>${startItem}-${endItem}</strong> di <strong>${_totalItems}</strong> articoli${bpInfo}
            &nbsp;•&nbsp; Pagina <strong>${_currentPage}</strong> di <strong>${_totalPages}</strong>
        </div>
        <div class="warehouse-pagination__controls">
            <button type="button" class="warehouse-pagination__btn" data-page="PREV" title="Pagina precedente" ${_currentPage <= 1 ? 'disabled' : ''}>
                <span class="material-symbols-rounded" style="font-size: 18px;">chevron_left</span>
                <span class="warehouse-pagination__btn-label">Precedente</span>
            </button>
    `;

    const pages = [];
    if (_totalPages <= 7) {
        for (let i = 1; i <= _totalPages; i++) pages.push(i);
    } else {
        pages.push(1);
        if (_currentPage > 3) {
            pages.push('...');
        }
        const start = Math.max(2, _currentPage - 1);
        const end = Math.min(_totalPages - 1, _currentPage + 1);
        for (let i = start; i <= end; i++) {
            pages.push(i);
        }
        if (_currentPage < _totalPages - 2) {
            pages.push('...');
        }
        pages.push(_totalPages);
    }

    pages.forEach(p => {
        if (p === '...') {
            html += `<span class="warehouse-pagination__ellipsis">…</span>`;
        } else {
            const isActive = p === _currentPage;
            html += `
                <button type="button" class="warehouse-pagination__btn ${isActive ? 'warehouse-pagination__btn--active' : ''}" data-page="${p}" ${isActive ? 'aria-current="page" disabled' : ''}>
                    ${p}
                </button>
            `;
        }
    });

    html += `
            <button type="button" class="warehouse-pagination__btn" data-page="NEXT" title="Pagina successiva" ${_currentPage >= _totalPages ? 'disabled' : ''}>
                <span class="warehouse-pagination__btn-label">Successivo</span>
                <span class="material-symbols-rounded" style="font-size: 18px;">chevron_right</span>
            </button>
        </div>
    `;

    paginationEl.innerHTML = html;

    // Robust event delegation on the pagination container
    paginationEl.addEventListener('click', async (e) => {
        const btn = e.target.closest('.warehouse-pagination__btn');
        if (!btn) return;
        if (btn.disabled || btn.hasAttribute('disabled') || btn.classList.contains('warehouse-pagination__btn--active')) {
            return;
        }

        e.preventDefault();
        e.stopPropagation();

        const targetPageStr = btn.dataset.page;
        let targetPage = _currentPage;
        if (targetPageStr === 'PREV') {
            targetPage = _currentPage - 1;
        } else if (targetPageStr === 'NEXT') {
            targetPage = _currentPage + 1;
        } else {
            targetPage = parseInt(targetPageStr, 10);
        }

        if (!isNaN(targetPage) && targetPage >= 1 && targetPage <= _totalPages && targetPage !== _currentPage) {
            const stockToggle = document.getElementById('warehouse-stock-toggle');
            const currentInStockOnly = stockToggle ? Boolean(stockToggle.checked) : inStockOnly;

            container.scrollTop = 0;
            if (_activeSearchQuery) {
                await executeWarehouseSearch(targetPage);
            } else {
                await fetchLatestItems(currentInStockOnly, targetPage);
            }
        }
    });

    container.appendChild(paginationEl);
}

async function executeWarehouseSearch(page = 1) {
    const container = document.getElementById('catalog-results');
    const searchInput = document.getElementById('warehouse-search-input');
    const searchBtn = document.getElementById('warehouse-search-btn');
    const clearBtn = document.getElementById('warehouse-search-clear');
    const stockToggle = document.getElementById('warehouse-stock-toggle');
    const feedbackEl = document.getElementById('warehouse-search-feedback');

    if (!container || !searchInput) return;

    const query = searchInput.value.trim();
    const inStockOnly = stockToggle ? Boolean(stockToggle.checked) : false;

    if (!query) {
        _activeSearchQuery = '';
        if (clearBtn) clearBtn.style.display = 'none';
        if (feedbackEl) {
            feedbackEl.style.display = 'none';
            feedbackEl.textContent = '';
        }
        const relOpt = document.getElementById('warehouse-sort-opt-relevance');
        if (relOpt) relOpt.style.display = 'none';
        _currentPage = 1;
        await fetchLatestItems(inStockOnly, 1);
        return;
    }

    // Cancel any previous in-flight warehouse fetch/search
    if (_warehouseAbortController) {
        _warehouseAbortController.abort();
    }
    _warehouseAbortController = new AbortController();
    const requestId = ++_currentWarehouseRequestId;

    _currentPage = Math.max(1, page);
    _activeSearchQuery = query;
    if (clearBtn) clearBtn.style.display = 'inline-flex';

    // Show loading state
    container.innerHTML = `
        <div class="pim-loading-state" style="padding: 50px 20px;">
            <div class="pim-loading-spinner"></div>
            <div style="font-size: 15px; color: var(--text-primary); margin-top: 4px;">Ricerca in corso...</div>
            <div style="font-size: 12px; color: var(--text-muted);">Elaborazione filtri per «${_esc(query)}»</div>
        </div>
    `;

    if (feedbackEl) {
        feedbackEl.style.display = 'block';
        feedbackEl.style.color = 'var(--text-muted)';
        feedbackEl.textContent = `Ricerca in corso per «${query}»...`;
    }

    if (searchBtn) searchBtn.disabled = true;

    try {
        const { sortBy, sortDir } = _getCurrentSort();
        const response = await api.catalogSearch(query, inStockOnly, _currentPage, _pageSize, sortBy, sortDir, { signal: _warehouseAbortController.signal });

        // Stale response guard: discard if another search or items fetch superseded this one
        if (requestId !== _currentWarehouseRequestId) return;

        const results = response.results || [];

        _totalItems = typeof response.total_items === 'number' ? response.total_items : results.length;
        _totalBlueprints = typeof response.total_blueprints === 'number' ? response.total_blueprints : 0;
        _totalPages = typeof response.total_pages === 'number' ? response.total_pages : Math.max(1, Math.ceil(_totalItems / _pageSize));

        // Manage relevance option visibility
        const relOpt = document.getElementById('warehouse-sort-opt-relevance');
        if (relOpt) {
            const hasKeywords = response.interpreted_plan && response.interpreted_plan.keywords && response.interpreted_plan.keywords.length > 0;
            relOpt.style.display = hasKeywords ? 'block' : 'none';
        }

        if (feedbackEl) {
            feedbackEl.style.display = 'block';
            feedbackEl.style.color = 'var(--text-secondary)';
            feedbackEl.textContent = response.message || `Trovati ${_totalItems} articoli`;
        }

        _renderResults(
            results,
            container,
            response.message || `Nessun articolo trovato per la ricerca «${_esc(query)}»${inStockOnly ? ' con giacenza disponibile' : ''}.`
        );

        _renderPagination(container, inStockOnly);

    } catch (err) {
        if (err.name === 'AbortError') return;
        if (requestId !== _currentWarehouseRequestId) return;
        console.error('Search error:', err);
        container.innerHTML = `<div style="text-align: center; padding: 40px; color: var(--error);">Errore durante la ricerca: ${_esc(err.message || 'Errore del server')}</div>`;
        if (feedbackEl) {
            feedbackEl.style.display = 'block';
            feedbackEl.style.color = 'var(--error)';
            feedbackEl.textContent = 'Errore durante l\'esecuzione della ricerca.';
        }
    } finally {
        if (requestId === _currentWarehouseRequestId) {
            if (searchBtn) searchBtn.disabled = false;
        }
    }
}

function _bindSearchControls() {
    const searchForm = document.getElementById('warehouse-search-form');
    const searchInput = document.getElementById('warehouse-search-input');
    const searchBtn = document.getElementById('warehouse-search-btn');
    const clearBtn = document.getElementById('warehouse-search-clear');
    const stockToggle = document.getElementById('warehouse-stock-toggle');
    const feedbackEl = document.getElementById('warehouse-search-feedback');

    if (searchForm) {
        searchForm.addEventListener('submit', (e) => {
            e.preventDefault();
            if (_emptyInputDebounceTimer) {
                clearTimeout(_emptyInputDebounceTimer);
                _emptyInputDebounceTimer = null;
            }
            executeWarehouseSearch();
        });
    }

    if (searchInput) {
        searchInput.addEventListener('input', () => {
            const hasText = searchInput.value.trim().length > 0;
            if (clearBtn) clearBtn.style.display = hasText ? 'inline-flex' : 'none';

            if (_emptyInputDebounceTimer) {
                clearTimeout(_emptyInputDebounceTimer);
                _emptyInputDebounceTimer = null;
            }

            if (!hasText) {
                if (feedbackEl) {
                    feedbackEl.style.display = 'none';
                    feedbackEl.textContent = '';
                }
                // Debounce restoring all items by 250ms so rapid clearing and typing doesn't race
                _emptyInputDebounceTimer = setTimeout(() => {
                    const currentVal = searchInput ? searchInput.value.trim() : '';
                    if (!currentVal) {
                        const inStockOnly = stockToggle ? Boolean(stockToggle.checked) : false;
                        _currentPage = 1;
                        fetchLatestItems(inStockOnly, 1);
                    }
                }, 250);
            }
        });

        searchInput.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' || e.keyCode === 13 || e.which === 13) {
                e.preventDefault();
                if (_emptyInputDebounceTimer) {
                    clearTimeout(_emptyInputDebounceTimer);
                    _emptyInputDebounceTimer = null;
                }
                executeWarehouseSearch();
            }
        });
    }

    if (searchBtn) {
        searchBtn.addEventListener('click', (e) => {
            e.preventDefault();
            if (_emptyInputDebounceTimer) {
                clearTimeout(_emptyInputDebounceTimer);
                _emptyInputDebounceTimer = null;
            }
            executeWarehouseSearch();
        });
    }

    if (clearBtn) {
        clearBtn.addEventListener('click', () => {
            if (_emptyInputDebounceTimer) {
                clearTimeout(_emptyInputDebounceTimer);
                _emptyInputDebounceTimer = null;
            }
            if (searchInput) {
                searchInput.value = '';
                searchInput.focus();
            }
            clearBtn.style.display = 'none';
            if (feedbackEl) {
                feedbackEl.style.display = 'none';
                feedbackEl.textContent = '';
            }
            const inStockOnly = stockToggle ? Boolean(stockToggle.checked) : false;
            _currentPage = 1;
            fetchLatestItems(inStockOnly, 1);
        });
    }

    const refreshBtn = document.getElementById('warehouse-refresh-btn');
    if (refreshBtn) {
        refreshBtn.addEventListener('click', async () => {
            if (_emptyInputDebounceTimer) {
                clearTimeout(_emptyInputDebounceTimer);
                _emptyInputDebounceTimer = null;
            }
            refreshBtn.classList.add('is-spinning');
            if (searchInput) {
                searchInput.value = '';
            }
            if (clearBtn) {
                clearBtn.style.display = 'none';
            }
            if (feedbackEl) {
                feedbackEl.style.display = 'none';
                feedbackEl.textContent = '';
            }
            if (stockToggle) {
                stockToggle.checked = false;
            }
            const sortSelect = document.getElementById('warehouse-sort-select');
            if (sortSelect) {
                sortSelect.value = 'date:desc';
            }
            const relOpt = document.getElementById('warehouse-sort-opt-relevance');
            if (relOpt) {
                relOpt.style.display = 'none';
            }
            _activeSearchQuery = '';
            _currentPage = 1;

            const container = document.getElementById('catalog-results');
            if (container) {
                container.scrollTop = 0;
                container.innerHTML = `
                    <div class="pim-loading-state" style="padding: 50px 20px;">
                        <div class="pim-loading-spinner"></div>
                        <div style="font-size: 15px; color: var(--text-primary); margin-top: 4px;">Ripristino magazzino in corso...</div>
                        <div style="font-size: 12px; color: var(--text-muted);">Ripristino vista completa senza filtri</div>
                    </div>
                `;
            }

            try {
                await fetchLatestItems(false, 1);
                await refreshWarehouseAnomaliesBadge();
            } finally {
                setTimeout(() => {
                    refreshBtn.classList.remove('is-spinning');
                }, 400);
            }
        });
    }

    if (stockToggle) {
        stockToggle.addEventListener('change', () => {
            const query = searchInput ? searchInput.value.trim() : '';
            if (query) {
                _currentPage = 1;
                executeWarehouseSearch(1);
            } else {
                _currentPage = 1;
                fetchLatestItems(Boolean(stockToggle.checked), 1);
            }
        });
    }

    const sortSelect = document.getElementById('warehouse-sort-select');
    if (sortSelect) {
        sortSelect.addEventListener('change', () => {
            const query = searchInput ? searchInput.value.trim() : '';
            _currentPage = 1;
            if (query) {
                executeWarehouseSearch(1);
            } else {
                const inStockOnly = stockToggle ? Boolean(stockToggle.checked) : false;
                fetchLatestItems(inStockOnly, 1);
            }
        });
    }

    // Camera Barcode Scanner for warehouse search bar (works on HTTP without SSL)
    setupBarcodeScanner({
        cameraInputId: 'warehouse-barcode-camera-input',
        triggerBtnIds: ['warehouse-barcode-scan-btn', 'warehouse-search-scan-btn'],
        onSuccess: (barcode) => {
            if (searchInput) {
                searchInput.value = barcode;
                if (clearBtn) clearBtn.style.display = 'inline-flex';
                executeWarehouseSearch();
            }
        },
        onError: () => {},
        showToastFn: _showToast,
    });

    // Multi-barcode hover tooltip for warehouse table
    _initMultiBarcodeTooltip();

    // Camera Barcode Scanner for dynamic barcode rows (mobile edit panel)
    setupBarcodeScanner({
        cameraInputId: 'mob-art-barcode-camera-input',
        triggerBtnIds: [],
        onSuccess: (barcode) => {
            if (_activeScanRowInput) {
                _activeScanRowInput.value = barcode;
                _activeScanRowInput.dispatchEvent(new Event('input', { bubbles: true }));
                _activeScanRowInput = null;
            }
        },
        onError: () => {
            _activeScanRowInput = null;
        },
        showToastFn: _showToast,
    });
}

let _activeScanRowInput = null;
let _barcodeTooltipBound = false;

function _initMultiBarcodeTooltip() {
    if (_barcodeTooltipBound) return;
    _barcodeTooltipBound = true;

    let tooltip = document.getElementById('ltdb-barcode-tooltip');
    if (!tooltip) {
        tooltip = document.createElement('div');
        tooltip.id = 'ltdb-barcode-tooltip';
        tooltip.className = 'ltdb-barcode-tooltip';
        document.body.appendChild(tooltip);
    }

    const positionTooltip = (anchor) => {
        const rect = anchor.getBoundingClientRect();
        tooltip.style.display = 'block';
        const tipRect = tooltip.getBoundingClientRect();
        let left = rect.left + (rect.width / 2) - (tipRect.width / 2);
        let top = rect.top - tipRect.height - 8;
        if (top < 8) {
            top = rect.bottom + 8;
        }
        left = Math.max(8, Math.min(left, window.innerWidth - tipRect.width - 8));
        tooltip.style.left = `${left}px`;
        tooltip.style.top = `${top}px`;
    };

    document.addEventListener('mouseover', (e) => {
        const badge = e.target.closest('.barcode-badge-more');
        if (!badge) return;
        let list = [];
        try {
            list = JSON.parse(badge.dataset.barcodes || '[]');
        } catch {
            list = [];
        }
        if (!Array.isArray(list) || list.length === 0) return;

        tooltip.innerHTML = `
            <div class="ltdb-barcode-tooltip__title">Barcode in stock (${list.length})</div>
            <div class="ltdb-barcode-tooltip__list">
                ${list.map((bc, idx) => `
                    <div class="ltdb-barcode-tooltip__item">
                        <span class="ltdb-barcode-tooltip__idx">#${idx + 1}</span>
                        <span>${_esc(bc)}</span>
                    </div>
                `).join('')}
            </div>
        `;
        positionTooltip(badge);
    });

    document.addEventListener('mouseout', (e) => {
        const badge = e.target.closest('.barcode-badge-more');
        if (badge) {
            if (e.relatedTarget && badge.contains(e.relatedTarget)) return;
            tooltip.style.display = 'none';
        }
    });

    document.addEventListener('scroll', () => {
        tooltip.style.display = 'none';
    }, true);
}

/**
 * Shared renderer for compact barcode + '+N' hover badge (table row and detail modal).
 * Shows the '+N' badge strictly when stock > 0 and there are multiple distinct barcodes.
 */
function _buildBarcodeDisplayHtml(item) {
    const rawList = Array.isArray(item.barcodes) && item.barcodes.length > 0
        ? item.barcodes
        : (item.barcode ? [item.barcode] : []);
    const distinctBarcodes = [...new Set(
        rawList.map(bc => (typeof bc === 'string' ? bc.trim() : '')).filter(Boolean)
    )];

    if (distinctBarcodes.length === 0) {
        return '';
    }

    const stockCount = Number(item.stock ?? 0);
    const extraCount = (stockCount > 0 && distinctBarcodes.length > 1)
        ? (distinctBarcodes.length - 1)
        : 0;
    const badgeHtml = extraCount > 0
        ? `<span class="barcode-badge-more" data-barcodes="${_esc(JSON.stringify(distinctBarcodes))}">+${extraCount}</span>`
        : '';

    return `<span>${_esc(distinctBarcodes[0])}</span>${badgeHtml}`;
}

function _resolveItemHasEan(item) {
    if (typeof item?.has_ean === 'boolean') {
        return item.has_ean;
    }
    const brandId = item?.brand_id;
    const brandName = (item?.brand_name || '').trim().toLowerCase();
    const brands = window.__LTDB_BRANDS__ || [];
    const match = brands.find(b =>
        (brandId && String(b.id) === String(brandId)) ||
        (brandName && (b.name || '').trim().toLowerCase() === brandName)
    );
    return match ? match.has_ean !== false : true;
}

/**
 * Shared tabular barcode controller for both desktop edit modal and mobile edit panel.
 * Supports explicit per-piece removal (`✕`), voluntary "Applica a tutte le righe" button,
 * zero auto-prefill on quantity increase, and defensive toast guard when trying to decrease
 * quantity numerically on a variant with multiple distinct EANs.
 */
function _createBarcodeTableController({
    tbodyId,
    emptyId,
    countBadgeId,
    qtyInputId,
    applyAllBtnId,
    labelId,
    withScanBtn = false,
}) {
    let initialPieces = [];
    let removedArticleIds = new Set();

    const _getEls = () => ({
        tbody: document.getElementById(tbodyId),
        emptyEl: document.getElementById(emptyId),
        badgeEl: document.getElementById(countBadgeId),
        qtyEl: document.getElementById(qtyInputId),
        applyAllBtn: applyAllBtnId ? document.getElementById(applyAllBtnId) : null,
        labelEl: labelId ? document.getElementById(labelId) : null,
    });

    const _readCurrentRows = (tbody) => {
        if (!tbody) return [];
        return Array.from(tbody.querySelectorAll('.edit-barcode-row')).map(row => {
            const inp = row.querySelector('.edit-piece-barcode');
            return {
                id: row.dataset.articleId || '',
                barcode: inp ? inp.value : '',
                isNew: row.dataset.isNew === 'true',
            };
        });
    };

    const _renderRows = (rows) => {
        const { tbody, emptyEl, badgeEl, qtyEl, applyAllBtn } = _getEls();
        if (!tbody) return;

        const table = tbody.closest('table');
        if (badgeEl) {
            badgeEl.textContent = rows.length === 1 ? '1 pezzo' : `${rows.length} pezzi`;
        }
        if (applyAllBtn) {
            applyAllBtn.style.display = rows.length > 1 ? 'inline-flex' : 'none';
        }

        if (rows.length === 0) {
            tbody.innerHTML = '';
            if (table) table.style.display = 'none';
            if (emptyEl) emptyEl.style.display = 'block';
            return;
        }

        if (table) table.style.display = 'table';
        if (emptyEl) emptyEl.style.display = 'none';

        tbody.innerHTML = rows.map((row, idx) => `
            <tr class="edit-barcode-row" data-article-id="${_esc(row.id || '')}" data-is-new="${row.isNew ? 'true' : 'false'}">
                <td>
                    <span class="edit-barcode-piece-label">Pezzo #${idx + 1}</span>
                    ${row.isNew || !row.id ? '<span class="edit-barcode-piece-tag">Nuovo</span>' : ''}
                </td>
                <td>
                    <input type="text" class="form-control edit-piece-barcode" value="${_esc(row.barcode || '')}" placeholder="Es. 8000000000017">
                </td>
                ${withScanBtn ? `
                <td style="text-align: center;">
                    <button type="button" class="btn-scan-field btn-scan-piece-barcode" title="Scansiona barcode con fotocamera" style="padding: 4px 8px;">
                        <span class="material-symbols-rounded" style="font-size: 16px;">photo_camera</span>
                    </button>
                </td>` : ''}
                <td style="text-align: center; width: 38px;">
                    <button type="button" class="action-btn action-btn--delete btn-remove-piece-row" data-row-index="${idx}" title="Rimuovi questo specifico pezzo dallo stock" style="padding: 4px 6px; font-size: 13px; line-height: 1;">
                        ✕
                    </button>
                </td>
            </tr>
        `).join('');

        tbody.querySelectorAll('.edit-piece-barcode').forEach(inp => {
            inp.addEventListener('input', () => {
                inp.style.borderColor = '';
            });
        });

        tbody.querySelectorAll('.btn-remove-piece-row').forEach(btn => {
            btn.addEventListener('click', (e) => {
                e.preventDefault();
                const rowIndex = parseInt(btn.dataset.rowIndex, 10);
                const currentRows = _readCurrentRows(tbody);
                if (isNaN(rowIndex) || rowIndex < 0 || rowIndex >= currentRows.length) return;
                const [removed] = currentRows.splice(rowIndex, 1);
                if (removed && removed.id) {
                    removedArticleIds.add(removed.id);
                }
                if (qtyEl) {
                    qtyEl.value = String(currentRows.length);
                }
                _renderRows(currentRows);
            });
        });

        if (withScanBtn) {
            tbody.querySelectorAll('.btn-scan-piece-barcode').forEach(btn => {
                btn.addEventListener('click', (e) => {
                    e.preventDefault();
                    const row = btn.closest('.edit-barcode-row');
                    _activeScanRowInput = row ? row.querySelector('.edit-piece-barcode') : null;
                    const camInput = document.getElementById('mob-art-barcode-camera-input');
                    if (camInput) {
                        camInput.value = '';
                        camInput.click();
                    }
                });
            });
        }
    };

    const _syncToQty = (targetQty) => {
        const { tbody, qtyEl } = _getEls();
        const clamped = Math.max(0, Math.min(500, isNaN(targetQty) ? 0 : targetQty));
        const rows = _readCurrentRows(tbody);

        // Increasing quantity always appends empty "Nuovo" rows (zero auto-prefill)
        while (rows.length < clamped) {
            rows.push({ id: '', barcode: '', isNew: true });
        }

        // First trim any unsaved newly added rows (!rows[rows.length - 1].id)
        while (rows.length > clamped && rows.length > 0 && !rows[rows.length - 1].id) {
            rows.pop();
        }

        // If quantity decrease still requires removing existing registered pieces:
        if (rows.length > clamped) {
            const distinctExistingBarcodes = new Set(
                rows
                    .filter(r => r.id && (r.barcode || '').trim())
                    .map(r => r.barcode.trim())
            );
            if (distinctExistingBarcodes.size > 1) {
                if (qtyEl) {
                    qtyEl.value = String(rows.length);
                }
                _showToast(
                    'Articolo con più barcode distinti: usa il tasto ✕ sulla singola riga per rimuovere il pezzo specifico.',
                    'error'
                );
                _renderRows(rows);
                return;
            }
            while (rows.length > clamped && rows.length > 0) {
                const popped = rows.pop();
                if (popped && popped.id) {
                    removedArticleIds.add(popped.id);
                }
            }
        }

        _renderRows(rows);
    };

    const { qtyEl, applyAllBtn } = _getEls();
    if (qtyEl) {
        const onQtyChange = () => {
            const val = parseInt(qtyEl.value, 10);
            _syncToQty(isNaN(val) ? 0 : val);
        };
        qtyEl.addEventListener('input', onQtyChange);
        qtyEl.addEventListener('change', onQtyChange);
    }

    if (applyAllBtn) {
        applyAllBtn.addEventListener('click', (e) => {
            e.preventDefault();
            const { tbody } = _getEls();
            const currentRows = _readCurrentRows(tbody);
            const sourceBc = currentRows
                .map(r => (r.barcode || '').replace(/\s+/g, ''))
                .find(Boolean) || '';
            if (!sourceBc) {
                _showToast('Inserisci prima un barcode in almeno una riga per copiarlo su tutte.', 'error');
                return;
            }
            currentRows.forEach(r => {
                r.barcode = sourceBc;
            });
            _renderRows(currentRows);
            _showToast('Barcode applicato a tutte le righe.');
        });
    }

    return {
        populate(item) {
            removedArticleIds = new Set();
            const brandHasEan = _resolveItemHasEan(item);
            const { labelEl } = _getEls();
            if (labelEl) {
                labelEl.textContent = brandHasEan
                    ? 'Barcode Pezzi in Stock (EAN) *'
                    : 'Barcode Pezzi in Stock (EAN)';
            }

            const stockQty = Math.max(0, parseInt(item.stock ?? 0, 10) || 0);
            if (Array.isArray(item.articles) && item.articles.length > 0) {
                initialPieces = item.articles.map(a => ({
                    id: a.id || '',
                    barcode: a.barcode || '',
                    isNew: !a.id,
                }));
            } else if (stockQty > 0) {
                const fallbackBcs = Array.isArray(item.barcodes) && item.barcodes.length > 0
                    ? item.barcodes
                    : (item.barcode ? [item.barcode] : []);
                initialPieces = Array.from({ length: stockQty }, (_, i) => ({
                    id: '',
                    barcode: fallbackBcs[i] || '',
                    isNew: true,
                }));
            } else {
                initialPieces = [];
            }

            const totalRows = Math.max(stockQty, initialPieces.length);
            const initialRows = [];
            for (let i = 0; i < totalRows; i++) {
                if (i < initialPieces.length) {
                    initialRows.push({ ...initialPieces[i] });
                } else {
                    initialRows.push({ id: '', barcode: '', isNew: true });
                }
            }
            _renderRows(initialRows);
        },
        collectUpdates() {
            const { tbody } = _getEls();
            if (!tbody) return [];
            return Array.from(tbody.querySelectorAll('.edit-barcode-row')).map(row => {
                const inp = row.querySelector('.edit-piece-barcode');
                const cleaned = inp ? (inp.value || '').replace(/\s+/g, '') : '';
                if (inp) {
                    inp.value = cleaned;
                    inp.style.borderColor = '';
                }
                return {
                    id: row.dataset.articleId || null,
                    barcode: cleaned || null,
                };
            });
        },
        getRemovedArticleIds() {
            return Array.from(removedArticleIds);
        },
        highlightEmptyInputs() {
            const { tbody } = _getEls();
            if (!tbody) return;
            tbody.querySelectorAll('.edit-piece-barcode').forEach(inp => {
                if (!(inp.value || '').trim()) {
                    inp.style.borderColor = 'var(--error)';
                }
            });
        },
        reset() {
            initialPieces = [];
            removedArticleIds = new Set();
            _renderRows([]);
        },
    };
}

let _desktopBarcodeController = null;
let _mobileBarcodeController = null;

function _getDesktopBarcodeController() {
    if (!_desktopBarcodeController) {
        _desktopBarcodeController = _createBarcodeTableController({
            tbodyId: 'edit-barcodes-tbody',
            emptyId: 'edit-barcodes-empty',
            countBadgeId: 'edit-barcode-count-badge',
            qtyInputId: 'edit-article-qty',
            applyAllBtnId: 'btn-edit-apply-all-barcodes',
            labelId: 'edit-barcode-section-label',
            withScanBtn: false,
        });
    }
    return _desktopBarcodeController;
}

function _getMobileBarcodeController() {
    if (!_mobileBarcodeController) {
        _mobileBarcodeController = _createBarcodeTableController({
            tbodyId: 'mob-barcodes-tbody',
            emptyId: 'mob-barcodes-empty',
            countBadgeId: 'mob-barcode-count-badge',
            qtyInputId: 'mob-art-qty',
            applyAllBtnId: 'btn-mob-apply-all-barcodes',
            labelId: 'mob-barcode-section-label',
            withScanBtn: true,
        });
    }
    return _mobileBarcodeController;
}

// ============================================================================
// Edit & Delete Modals Logic
// ============================================================================

function _bindArticleModals() {
    const modalEdit = document.getElementById('modal-edit-article');
    const formEdit = document.getElementById('form-edit-article');
    const btnCloseEdit = document.getElementById('btn-close-edit-article');
    const btnCancelEdit = document.getElementById('btn-cancel-edit-article');

    const modalDelete = document.getElementById('modal-delete-article');
    const btnCloseDelete = document.getElementById('btn-close-delete-article');
    const btnCancelDelete = document.getElementById('btn-cancel-delete-article');
    const btnConfirmDelete = document.getElementById('btn-confirm-delete-article');

    if (btnCloseEdit) btnCloseEdit.addEventListener('click', closeEditArticleModal);
    if (btnCancelEdit) btnCancelEdit.addEventListener('click', closeEditArticleModal);
    if (formEdit) formEdit.addEventListener('submit', _handleSaveEditArticle);
    if (modalEdit) {
        modalEdit.addEventListener('click', (e) => {
            if (e.target === modalEdit) closeEditArticleModal();
        });
    }

    if (btnCloseDelete) btnCloseDelete.addEventListener('click', closeDeleteArticleModal);
    if (btnCancelDelete) btnCancelDelete.addEventListener('click', closeDeleteArticleModal);
    if (btnConfirmDelete) btnConfirmDelete.addEventListener('click', _handleConfirmDeleteArticle);
    if (modalDelete) {
        modalDelete.addEventListener('click', (e) => {
            if (e.target === modalDelete) closeDeleteArticleModal();
        });
    }

    // Mobile Article Panel Controls
    const btnBackMobile = document.getElementById('btn-article-panel-back');
    const btnDeleteMobile = document.getElementById('btn-article-panel-delete');
    const formMobile = document.getElementById('form-article-mobile');
    const photoWrapMobile = document.getElementById('mob-art-photo-wrap');

    if (btnBackMobile) btnBackMobile.addEventListener('click', closeArticleMobilePanel);
    if (btnDeleteMobile) {
        btnDeleteMobile.addEventListener('click', () => {
            if (_currentMobileArticle) {
                openDeleteArticleModal(_currentMobileArticle);
            }
        });
    }
    if (formMobile) formMobile.addEventListener('submit', _handleSaveArticleMobile);
    if (photoWrapMobile) {
        photoWrapMobile.addEventListener('click', () => {
            if (_currentMobileArticle && _currentMobileArticle.photo_id) {
                openImageModal(api.getPhotoUrl(_currentMobileArticle.photo_id), _currentMobileArticle.article_name);
            }
        });
    }

    // Desktop photo buttons
    const btnUploadDesktop = document.getElementById('btn-edit-art-upload-photo');
    if (btnUploadDesktop) {
        btnUploadDesktop.addEventListener('click', () => {
            if (!_editingItem) return;
            const color = document.getElementById('edit-article-color')?.value.trim() || (_editingItem.colors && _editingItem.colors.length > 0 ? _editingItem.colors[0] : '');
            requestPhotoUpload({
                onSuccess: async (compressedBlob) => {
                    // Instant local preview
                    const blobUrl = URL.createObjectURL(compressedBlob);
                    const img = document.getElementById('edit-art-photo');
                    const placeholder = document.getElementById('edit-art-photo-placeholder');
                    if (img && placeholder) {
                        img.src = blobUrl;
                        img.style.display = 'block';
                        placeholder.style.display = 'none';
                    }
                    _showToast('Caricamento foto in corso...', 'info');
                    try {
                        const res = await api.uploadCatalogPhoto(_editingItem.blueprint_id, compressedBlob, color);
                        if (res && res.photo_id) {
                            api.invalidatePhotoCache(res.photo_id);
                            _editingItem.photo_id = res.photo_id;
                            _updateArticlePhotoPreview('desktop', res.photo_id, true);
                            _showToast('Foto aggiornata con successo!');
                            await _refreshWarehouseView();
                        }
                    } catch (err) {
                        _showToast(err.message || 'Errore durante il caricamento della foto.', 'error');
                        _updateArticlePhotoPreview('desktop', _editingItem.photo_id, false);
                    }
                },
                onError: (err) => {
                    _showToast('Errore durante la selezione della foto: ' + (err.message || err), 'error');
                }
            });
        });
    }

    const btnGoogleDesktop = document.getElementById('btn-edit-art-search-google');
    if (btnGoogleDesktop) {
        btnGoogleDesktop.addEventListener('click', () => {
            if (!_editingItem) return;
            const color = document.getElementById('edit-article-color')?.value.trim() || (_editingItem.colors && _editingItem.colors.length > 0 ? _editingItem.colors[0] : '');
            const q = `${_editingItem.brand_name || ''} ${_extractBaseArticleName(_editingItem)} ${color}`.trim();
            const searchUrl = `https://www.google.com/search?tbm=isch&q=${encodeURIComponent(q)}`;
            window.open(searchUrl, '_blank', 'noopener,noreferrer');
            _openCatalogPhotoUrlModal('desktop', _editingItem);
        });
    }

    // Mobile panel photo buttons
    const btnUploadMobile = document.getElementById('btn-mob-art-upload-photo');
    if (btnUploadMobile) {
        btnUploadMobile.addEventListener('click', () => {
            if (!_currentMobileArticle) return;
            const color = document.getElementById('mob-art-color')?.value.trim() || (_currentMobileArticle.colors && _currentMobileArticle.colors.length > 0 ? _currentMobileArticle.colors[0] : '');
            requestPhotoUpload({
                onSuccess: async (compressedBlob) => {
                    // Instant local preview
                    const blobUrl = URL.createObjectURL(compressedBlob);
                    const img = document.getElementById('mob-art-photo');
                    const placeholder = document.getElementById('mob-art-photo-placeholder');
                    if (img && placeholder) {
                        img.src = blobUrl;
                        img.style.display = 'block';
                        placeholder.style.display = 'none';
                    }
                    _showToast('Caricamento foto in corso...', 'info');
                    try {
                        const res = await api.uploadCatalogPhoto(_currentMobileArticle.blueprint_id, compressedBlob, color);
                        if (res && res.photo_id) {
                            api.invalidatePhotoCache(res.photo_id);
                            _currentMobileArticle.photo_id = res.photo_id;
                            _updateArticlePhotoPreview('mobile', res.photo_id, true);
                            _showToast('Foto aggiornata con successo!');
                            await _refreshWarehouseView();
                        }
                    } catch (err) {
                        _showToast(err.message || 'Errore durante il caricamento della foto.', 'error');
                        _updateArticlePhotoPreview('mobile', _currentMobileArticle.photo_id, false);
                    }
                },
                onError: (err) => {
                    _showToast('Errore durante la selezione della foto: ' + (err.message || err), 'error');
                }
            });
        });
    }

    const btnGoogleMobile = document.getElementById('btn-mob-art-search-google');
    if (btnGoogleMobile) {
        btnGoogleMobile.addEventListener('click', () => {
            if (!_currentMobileArticle) return;
            const color = document.getElementById('mob-art-color')?.value.trim() || (_currentMobileArticle.colors && _currentMobileArticle.colors.length > 0 ? _currentMobileArticle.colors[0] : '');
            const q = `${_currentMobileArticle.brand_name || ''} ${_extractBaseArticleName(_currentMobileArticle)} ${color}`.trim();
            const searchUrl = `https://www.google.com/search?tbm=isch&q=${encodeURIComponent(q)}`;
            window.open(searchUrl, '_blank', 'noopener,noreferrer');
            _openCatalogPhotoUrlModal('mobile', _currentMobileArticle);
        });
    }
}

function _updateArticlePhotoPreview(target, photoId, forceBust = false) {
    if (!photoId) {
        if (target === 'desktop' || target === 'both') {
            const img = document.getElementById('edit-art-photo');
            const placeholder = document.getElementById('edit-art-photo-placeholder');
            if (img && placeholder) {
                img.src = '';
                img.style.display = 'none';
                placeholder.style.display = 'block';
            }
        }
        if (target === 'mobile' || target === 'both') {
            const img = document.getElementById('mob-art-photo');
            const placeholder = document.getElementById('mob-art-photo-placeholder');
            if (img && placeholder) {
                img.src = '';
                img.style.display = 'none';
                placeholder.style.display = 'block';
            }
        }
        return;
    }

    if (forceBust) {
        api.invalidatePhotoCache(photoId);
    }
    const photoUrl = api.getPhotoUrl(photoId);
    if (target === 'desktop' || target === 'both') {
        const img = document.getElementById('edit-art-photo');
        const placeholder = document.getElementById('edit-art-photo-placeholder');
        if (img && placeholder) {
            img.src = photoUrl;
            img.style.display = 'block';
            placeholder.style.display = 'none';
        }
    }
    if (target === 'mobile' || target === 'both') {
        const img = document.getElementById('mob-art-photo');
        const placeholder = document.getElementById('mob-art-photo-placeholder');
        if (img && placeholder) {
            img.src = photoUrl;
            img.style.display = 'block';
            placeholder.style.display = 'none';
        }
    }
}

let _brandCategoriesCache = {};

async function _loadBrandCategories(brandId) {
    if (!brandId) return {};
    if (_brandCategoriesCache[brandId]) return _brandCategoriesCache[brandId];
    try {
        const res = await api.getBrandCategories(brandId);
        _brandCategoriesCache[brandId] = res.data || res || {};
        return _brandCategoriesCache[brandId];
    } catch (e) {
        console.error("Failed to load brand categories:", e);
        return {};
    }
}

function _resolveBrandId(item) {
    if (item.brand_id) return item.brand_id;
    const brands = window.__LTDB_BRANDS__ || [];
    const b = brands.find(x => x.name.toLowerCase() === (item.brand_name || '').toLowerCase());
    return b ? b.id : null;
}

function _populateCategoryDropdowns(macroSelect, subSelect, hierarchy, currentMacro, currentSub) {
    if (!macroSelect || !subSelect) return;
    const hasHierarchy = hierarchy && Object.keys(hierarchy).length > 0;

    let macroHtml = '<option value="">Macro Categoria...</option>';
    if (hasHierarchy) {
        macroHtml += Object.keys(hierarchy).map(c =>
            `<option value="${_esc(c)}" ${c.toLowerCase() === (currentMacro || '').toLowerCase() ? 'selected' : ''}>${_esc(c)}</option>`
        ).join('');
    } else if (currentMacro) {
        macroHtml += `<option value="${_esc(currentMacro)}" selected>${_esc(currentMacro)}</option>`;
    }
    macroSelect.innerHTML = macroHtml;

    function _updateSubOptions(selectedMacro, selectedSub) {
        let subHtml = '<option value="">Sotto Categoria...</option>';
        if (hasHierarchy && selectedMacro && hierarchy[selectedMacro]) {
            const subs = Object.keys(hierarchy[selectedMacro].sub_categories || {});
            subHtml += subs.map(sc =>
                `<option value="${_esc(sc)}" ${sc.toLowerCase() === (selectedSub || '').toLowerCase() ? 'selected' : ''}>${_esc(sc)}</option>`
            ).join('');
        } else if (selectedSub) {
            subHtml += `<option value="${_esc(selectedSub)}" selected>${_esc(selectedSub)}</option>`;
        }
        subSelect.innerHTML = subHtml;
    }

    _updateSubOptions(macroSelect.value, currentSub);
    macroSelect.onchange = () => {
        _updateSubOptions(macroSelect.value, '');
    };
}

function openEditArticleModal(item) {
    _editingItem = item;
    const modalEdit = document.getElementById('modal-edit-article');
    const inputName = document.getElementById('edit-article-name');
    const inputColor = document.getElementById('edit-article-color');
    const inputVendorCode = document.getElementById('edit-article-vendor-code');
    const inputDesc = document.getElementById('edit-article-description');
    const inputExtDesc = document.getElementById('edit-article-ext-description');
    const inputTags = document.getElementById('edit-article-tags');
    const inputMaterials = document.getElementById('edit-article-materials');
    const inputQty = document.getElementById('edit-article-qty');
    const macroSelect = document.getElementById('edit-article-macro-cat');
    const subSelect = document.getElementById('edit-article-sub-cat');

    if (!modalEdit) return;

    if (inputName) inputName.value = _extractBaseArticleName(item);
    if (inputColor) inputColor.value = (item.colors && item.colors.length > 0) ? item.colors.join(', ') : '';
    if (inputVendorCode) inputVendorCode.value = item.vendor_code || '';
    if (inputDesc) inputDesc.value = item.description || '';
    if (inputExtDesc) inputExtDesc.value = item.extended_description || '';
    if (inputTags) inputTags.value = (item.tags || []).join(', ');
    if (inputMaterials) inputMaterials.value = (item.materials || []).join(', ');
    if (inputQty) inputQty.value = item.stock ?? 0;

    _getDesktopBarcodeController().populate(item);

    const brandId = _resolveBrandId(item);
    if (macroSelect && subSelect) {
        _populateCategoryDropdowns(macroSelect, subSelect, {}, item.category_name, item.sub_category_name);
        if (brandId) {
            _loadBrandCategories(brandId).then(hierarchy => {
                _populateCategoryDropdowns(macroSelect, subSelect, hierarchy, item.category_name, item.sub_category_name);
            });
        }
    }

    // Photo preview setup
    const photoImg = document.getElementById('edit-art-photo');
    const photoPlaceholder = document.getElementById('edit-art-photo-placeholder');
    const photoWrap = document.getElementById('edit-art-photo-wrap');

    const hasPhoto = Boolean(item.photo_id);
    const photoUrl = hasPhoto ? api.getPhotoUrl(item.photo_id) : '';

    if (photoImg && photoPlaceholder) {
        if (hasPhoto) {
            photoImg.src = photoUrl;
            photoImg.style.display = 'block';
            photoPlaceholder.style.display = 'none';
        } else {
            photoImg.src = '';
            photoImg.style.display = 'none';
            photoPlaceholder.style.display = 'block';
        }
    }
    if (photoWrap) {
        photoWrap.onclick = () => {
            if (_editingItem && _editingItem.photo_id) {
                openImageModal(api.getPhotoUrl(_editingItem.photo_id), _editingItem.article_name);
            }
        };
    }

    modalEdit.classList.add('active');
    setTimeout(() => {
        if (inputName) inputName.focus();
    }, 100);
}

function closeEditArticleModal() {
    const modalEdit = document.getElementById('modal-edit-article');
    const formEdit = document.getElementById('form-edit-article');
    if (modalEdit) modalEdit.classList.remove('active');
    if (formEdit) formEdit.reset();
    _getDesktopBarcodeController().reset();
    _editingItem = null;
}

function confirmZeroStock() {
    return new Promise((resolve) => {
        const modal = document.getElementById('modal-confirm-zero-stock');
        const btnCancel = document.getElementById('btn-cancel-zero-stock');
        const btnClose = document.getElementById('btn-close-zero-stock');
        const btnConfirm = document.getElementById('btn-confirm-zero-stock');

        if (!modal) {
            const ok = window.confirm(
                "Attenzione: Stai impostando la quantità a 0.\n\n" +
                "Se l'articolo è stato venduto e deve ancora essere riconciliato con le vendite (Cassa/Excel), " +
                "azzerando la giacenza non sarà più possibile riconciliarlo in automatico.\n\n" +
                "Vuoi procedere comunque con l'azzeramento?"
            );
            resolve(ok);
            return;
        }

        const cleanup = () => {
            modal.classList.remove('active');
            btnCancel?.removeEventListener('click', onCancel);
            btnClose?.removeEventListener('click', onCancel);
            btnConfirm?.removeEventListener('click', onConfirm);
            modal.removeEventListener('click', onBackdrop);
        };

        const onCancel = () => {
            cleanup();
            resolve(false);
        };

        const onConfirm = () => {
            cleanup();
            resolve(true);
        };

        const onBackdrop = (e) => {
            if (e.target === modal) {
                cleanup();
                resolve(false);
            }
        };

        btnCancel?.addEventListener('click', onCancel);
        btnClose?.addEventListener('click', onCancel);
        btnConfirm?.addEventListener('click', onConfirm);
        modal.addEventListener('click', onBackdrop);

        modal.classList.add('active');
    });
}

async function _handleSaveEditArticle(e) {
    e.preventDefault();
    if (!_editingItem) return;

    const inputName = document.getElementById('edit-article-name');
    const inputColor = document.getElementById('edit-article-color');
    const inputVendorCode = document.getElementById('edit-article-vendor-code');
    const inputDesc = document.getElementById('edit-article-description');
    const inputExtDesc = document.getElementById('edit-article-ext-description');
    const inputTags = document.getElementById('edit-article-tags');
    const inputMaterials = document.getElementById('edit-article-materials');
    const inputQty = document.getElementById('edit-article-qty');
    const macroSelect = document.getElementById('edit-article-macro-cat');
    const subSelect = document.getElementById('edit-article-sub-cat');
    const btnSave = document.getElementById('btn-save-edit-article');

    const articleName = inputName ? inputName.value.trim() : '';
    const newColor = inputColor ? inputColor.value.trim() : '';
    const vendorCode = inputVendorCode ? inputVendorCode.value.trim() : '';
    const desktopCtrl = _getDesktopBarcodeController();
    const articlesUpdate = desktopCtrl.collectUpdates();
    const removedArticleIds = desktopCtrl.getRemovedArticleIds();
    const barcode = articlesUpdate.find(a => a.barcode)?.barcode || '';
    const description = inputDesc ? inputDesc.value.trim() : '';
    const extendedDescription = inputExtDesc ? inputExtDesc.value.trim() : '';
    const tags = (inputTags ? inputTags.value : '')
        .split(',')
        .map(s => s.trim().toLowerCase())
        .filter(Boolean);
    const materials = (inputMaterials ? inputMaterials.value : '')
        .split(',')
        .map(s => s.trim().toLowerCase())
        .filter(Boolean);

    const rawQty = inputQty ? parseInt(inputQty.value, 10) : 0;
    const newQty = isNaN(rawQty) ? 0 : Math.max(0, rawQty);
    const newMacroCat = macroSelect ? macroSelect.value.trim() : '';
    const newSubCat = subSelect ? subSelect.value.trim() : '';

    if (!articleName) {
        _showToast('Il nome dell\'articolo non può essere vuoto.', 'error');
        return;
    }
    if (!description) {
        _showToast('La descrizione breve non può essere vuota.', 'error');
        return;
    }
    if (tags.length === 0) {
        _showToast('Inserisci almeno un tag.', 'error');
        return;
    }

    const brandHasEan = _resolveItemHasEan(_editingItem);
    if (brandHasEan && newQty > 0) {
        if (articlesUpdate.length < newQty || articlesUpdate.slice(0, newQty).some(a => !a.barcode)) {
            desktopCtrl.highlightEmptyInputs();
            _showToast('Tutti i pezzi in stock devono avere un codice Barcode / EAN compilato per questo brand.', 'error');
            return;
        }
    }

    if (newQty === 0 && (_editingItem.stock ?? 0) > 0) {
        const confirmed = await confirmZeroStock();
        if (!confirmed) return;
    }

    const color = _editingItem.colors && _editingItem.colors.length > 0 ? _editingItem.colors[0] : null;
    const payload = {
        article_name: articleName,
        description: description,
        extended_description: extendedDescription,
        tags: tags,
        materials: materials,
        vendor_code: vendorCode,
        barcode: barcode,
        articles: articlesUpdate,
        removed_article_ids: removedArticleIds,
        color: color,
        new_color: newColor,
        quantity: newQty,
        category_name: newMacroCat,
        sub_category_name: newSubCat
    };

    if (btnSave) {
        btnSave.disabled = true;
        btnSave.textContent = 'Salvataggio...';
    }

    try {
        await api.patchCatalogItem(_editingItem.blueprint_id, payload);
        closeEditArticleModal();

        const detailOverlay = document.getElementById('article-fullscreen-modal');
        if (detailOverlay) detailOverlay.style.display = 'none';

        await _refreshWarehouseView();
    } catch (err) {
        _showToast(err.message || 'Errore durante l\'aggiornamento.', 'error');
    } finally {
        if (btnSave) {
            btnSave.disabled = false;
            btnSave.textContent = 'Salva Modifiche';
        }
    }
}

function openDeleteArticleModal(item) {
    if (_isDeletingArticle) return;
    _deletingItem = item;
    const modalDelete = document.getElementById('modal-delete-article');
    const deleteMsg = document.getElementById('delete-article-msg');
    const btnConfirm = document.getElementById('btn-confirm-delete-article');
    if (!modalDelete) return;

    if (btnConfirm) {
        btnConfirm.disabled = false;
        btnConfirm.textContent = 'Elimina';
    }

    if (deleteMsg) {
        deleteMsg.textContent = `Sei sicuro di voler eliminare l'articolo "${item.article_name}" dal magazzino?`;
    }
    modalDelete.classList.add('active');
}

function closeDeleteArticleModal() {
    const modalDelete = document.getElementById('modal-delete-article');
    if (modalDelete) modalDelete.classList.remove('active');
    const btnConfirm = document.getElementById('btn-confirm-delete-article');
    if (btnConfirm) {
        btnConfirm.disabled = false;
        btnConfirm.textContent = 'Elimina';
    }
    _deletingItem = null;
}

async function _handleConfirmDeleteArticle() {
    if (!_deletingItem || _isDeletingArticle) return;
    _isDeletingArticle = true;

    const itemToDelete = _deletingItem;
    const blueprintId = itemToDelete.blueprint_id;
    const color = itemToDelete.colors && itemToDelete.colors.length > 0 ? itemToDelete.colors[0] : null;
    const btnConfirm = document.getElementById('btn-confirm-delete-article');

    if (btnConfirm) {
        btnConfirm.disabled = true;
        btnConfirm.textContent = 'Eliminazione...';
    }

    // Optimistically mark matching row(s) to prevent repeated clicks
    const matchingRows = document.querySelectorAll(
        color
            ? `tr.warehouse-row[data-blueprint-id="${blueprintId}"][data-color="${color}"]`
            : `tr.warehouse-row[data-blueprint-id="${blueprintId}"]`
    );
    matchingRows.forEach(row => {
        row.style.opacity = '0.35';
        row.style.pointerEvents = 'none';
    });

    try {
        await api.deleteCatalogItem(blueprintId, color);
        _showToast('Articolo eliminato con successo.');

        // Always close modal and detail overlays immediately
        closeDeleteArticleModal();

        const detailOverlay = document.getElementById('article-fullscreen-modal');
        if (detailOverlay) detailOverlay.style.display = 'none';
        closeArticleMobilePanel();

        await _refreshWarehouseView();
    } catch (err) {
        const isNotFound = err.message && (err.message.includes('404') || err.message.toLowerCase().includes('not found'));
        if (isNotFound) {
            _showToast('Articolo non presente o già rimosso dal magazzino.', 'system');
        } else {
            _showToast(err.message || 'Errore durante l\'eliminazione.', 'error');
        }

        // Always close modal on error so the user is never trapped by the backdrop
        closeDeleteArticleModal();

        const detailOverlay = document.getElementById('article-fullscreen-modal');
        if (detailOverlay) detailOverlay.style.display = 'none';
        closeArticleMobilePanel();

        // Resync view to eliminate any stale records
        await _refreshWarehouseView();
    } finally {
        _isDeletingArticle = false;
        if (btnConfirm) {
            btnConfirm.disabled = false;
            btnConfirm.textContent = 'Elimina';
        }
    }
}

// ============================================================================
// Mobile Article Panel Logic
// ============================================================================

export function openArticleMobilePanel(item) {
    _currentMobileArticle = item;
    const container = document.getElementById('magazzino-container');
    const panel = document.getElementById('article-mobile-panel');
    if (!container || !panel) return;

    const photoImg = document.getElementById('mob-art-photo');
    const photoPlaceholder = document.getElementById('mob-art-photo-placeholder');
    const brandEl = document.getElementById('mob-art-brand');
    const catEl = document.getElementById('mob-art-category');
    const stockEl = document.getElementById('mob-art-stock');

    const nameInput = document.getElementById('mob-art-name');
    const colorInput = document.getElementById('mob-art-color');
    const vendorInput = document.getElementById('mob-art-vendor-code');
    const descInput = document.getElementById('mob-art-description');
    const extDescInput = document.getElementById('mob-art-ext-description');
    const tagsInput = document.getElementById('mob-art-tags');
    const materialsInput = document.getElementById('mob-art-materials');

    const hasPhoto = Boolean(item.photo_id);
    const photoUrl = hasPhoto ? api.getPhotoUrl(item.photo_id) : '';

    if (photoImg && photoPlaceholder) {
        if (hasPhoto) {
            photoImg.src = photoUrl;
            photoImg.style.display = 'block';
            photoPlaceholder.style.display = 'none';
        } else {
            photoImg.src = '';
            photoImg.style.display = 'none';
            photoPlaceholder.style.display = 'block';
        }
    }

    if (brandEl) brandEl.textContent = item.brand_name || '';
    if (catEl) {
        if (item.category_name && item.sub_category_name) {
            catEl.textContent = `${item.category_name} ↳ ${item.sub_category_name}`;
        } else {
            catEl.textContent = item.category_name || item.sub_category_name || '-';
        }
    }
    if (stockEl) {
        const stockLabel = item.stock > 0 ? `Disponibile (${item.stock})` : 'Esaurito';
        const stockClass = item.stock > 5 ? 'available' : (item.stock > 0 ? 'low' : 'zero');
        stockEl.className = `stock-badge stock-badge--${stockClass}`;
        stockEl.textContent = stockLabel;
    }

    if (nameInput) nameInput.value = _extractBaseArticleName(item);
    if (colorInput) colorInput.value = (item.colors && item.colors.length > 0) ? item.colors.join(', ') : '';
    if (vendorInput) vendorInput.value = item.vendor_code || '';
    if (descInput) descInput.value = item.description || '';
    if (extDescInput) extDescInput.value = item.extended_description || '';
    if (tagsInput) tagsInput.value = (item.tags || []).join(', ');
    if (materialsInput) materialsInput.value = (item.materials || []).join(', ');

    const inputQtyMobile = document.getElementById('mob-art-qty');
    if (inputQtyMobile) inputQtyMobile.value = item.stock ?? 0;

    _getMobileBarcodeController().populate(item);

    const macroSelectMobile = document.getElementById('mob-art-macro-cat');
    const subSelectMobile = document.getElementById('mob-art-sub-cat');
    const brandIdMobile = _resolveBrandId(item);
    if (macroSelectMobile && subSelectMobile) {
        _populateCategoryDropdowns(macroSelectMobile, subSelectMobile, {}, item.category_name, item.sub_category_name);
        if (brandIdMobile) {
            _loadBrandCategories(brandIdMobile).then(hierarchy => {
                _populateCategoryDropdowns(macroSelectMobile, subSelectMobile, hierarchy, item.category_name, item.sub_category_name);
            });
        }
    }

    container.classList.add('mobile-panel-open');
}

export function closeArticleMobilePanel() {
    const container = document.getElementById('magazzino-container');
    if (container) container.classList.remove('mobile-panel-open');
    _getMobileBarcodeController().reset();
    _currentMobileArticle = null;
}

async function _handleSaveArticleMobile(e) {
    e.preventDefault();
    if (!_currentMobileArticle) return;

    const nameInput = document.getElementById('mob-art-name');
    const colorInput = document.getElementById('mob-art-color');
    const vendorInput = document.getElementById('mob-art-vendor-code');
    const descInput = document.getElementById('mob-art-description');
    const extDescInput = document.getElementById('mob-art-ext-description');
    const tagsInput = document.getElementById('mob-art-tags');
    const materialsInput = document.getElementById('mob-art-materials');
    const inputQtyMobile = document.getElementById('mob-art-qty');
    const macroSelectMobile = document.getElementById('mob-art-macro-cat');
    const subSelectMobile = document.getElementById('mob-art-sub-cat');
    const btnSave = document.getElementById('btn-save-article-mobile');

    const articleName = nameInput ? nameInput.value.trim() : '';
    const newColor = colorInput ? colorInput.value.trim() : '';
    const vendorCode = vendorInput ? vendorInput.value.trim() : '';
    const mobileCtrl = _getMobileBarcodeController();
    const articlesUpdate = mobileCtrl.collectUpdates();
    const removedArticleIds = mobileCtrl.getRemovedArticleIds();
    const barcode = articlesUpdate.find(a => a.barcode)?.barcode || '';
    const description = descInput ? descInput.value.trim() : '';
    const extendedDescription = extDescInput ? extDescInput.value.trim() : '';
    const tags = (tagsInput ? tagsInput.value : '')
        .split(',')
        .map(s => s.trim().toLowerCase())
        .filter(Boolean);
    const materials = (materialsInput ? materialsInput.value : '')
        .split(',')
        .map(s => s.trim().toLowerCase())
        .filter(Boolean);

    const rawQty = inputQtyMobile ? parseInt(inputQtyMobile.value, 10) : 0;
    const newQty = isNaN(rawQty) ? 0 : Math.max(0, rawQty);
    const newMacroCat = macroSelectMobile ? macroSelectMobile.value.trim() : '';
    const newSubCat = subSelectMobile ? subSelectMobile.value.trim() : '';

    if (!articleName) {
        _showToast('Il nome dell\'articolo non può essere vuoto.', 'error');
        return;
    }
    if (!description) {
        _showToast('La descrizione breve non può essere vuota.', 'error');
        return;
    }
    if (tags.length === 0) {
        _showToast('Inserisci almeno un tag.', 'error');
        return;
    }

    const brandHasEan = _resolveItemHasEan(_currentMobileArticle);
    if (brandHasEan && newQty > 0) {
        if (articlesUpdate.length < newQty || articlesUpdate.slice(0, newQty).some(a => !a.barcode)) {
            mobileCtrl.highlightEmptyInputs();
            _showToast('Tutti i pezzi in stock devono avere un codice Barcode / EAN compilato per questo brand.', 'error');
            return;
        }
    }

    if (newQty === 0 && (_currentMobileArticle.stock ?? 0) > 0) {
        const confirmed = await confirmZeroStock();
        if (!confirmed) return;
    }

    const color = _currentMobileArticle.colors && _currentMobileArticle.colors.length > 0 ? _currentMobileArticle.colors[0] : null;
    const payload = {
        article_name: articleName,
        description: description,
        extended_description: extendedDescription,
        tags: tags,
        materials: materials,
        vendor_code: vendorCode,
        barcode: barcode,
        articles: articlesUpdate,
        removed_article_ids: removedArticleIds,
        color: color,
        new_color: newColor,
        quantity: newQty,
        category_name: newMacroCat,
        sub_category_name: newSubCat
    };

    if (btnSave) {
        btnSave.disabled = true;
        btnSave.textContent = 'Salvataggio...';
    }

    try {
        await api.patchCatalogItem(_currentMobileArticle.blueprint_id, payload);
        closeArticleMobilePanel();
        await _refreshWarehouseView();
    } catch (err) {
        _showToast(err.message || 'Errore durante l\'aggiornamento.', 'error');
    } finally {
        if (btnSave) {
            btnSave.disabled = false;
            btnSave.textContent = 'Salva Modifiche';
        }
    }
}

// ============================================================================
// Fullscreen Image Lightbox & Fullscreen Article Detail View
// ============================================================================

function showImageFullscreen(imageUrl, altText = '') {
    openImageModal(imageUrl, altText);
}

function showArticleFullscreen(item) {
    let overlay = document.getElementById('article-fullscreen-modal');
    if (!overlay) {
        overlay = document.createElement('div');
        overlay.id = 'article-fullscreen-modal';
        overlay.style.position = 'fixed';
        overlay.style.top = '0';
        overlay.style.left = '0';
        overlay.style.width = '100vw';
        overlay.style.height = '100vh';
        overlay.style.backgroundColor = 'rgba(0,0,0,0.85)';
        overlay.style.zIndex = '10000';
        overlay.style.display = 'none';
        overlay.style.justifyContent = 'center';
        overlay.style.alignItems = 'center';
        overlay.style.backdropFilter = 'blur(4px)';
        document.body.appendChild(overlay);

        overlay.addEventListener('click', (e) => {
            if (e.target === overlay || e.target.closest('.close-article-modal')) {
                overlay.style.display = 'none';
            }
        });
    }

    const hasPhoto = Boolean(item.photo_id);
    const photoUrl = hasPhoto ? api.getPhotoUrl(item.photo_id) : '';
    const photoHtml = hasPhoto
        ? `<div class="fullscreen-article-photo" style="width:100%; height:100%; display:flex; justify-content:center; align-items:center; overflow:hidden; border-radius:10px; background:var(--bg-app); cursor:zoom-in;">
               <img src="${photoUrl}" style="width:100%; height:100%; max-height:68vh; object-fit:contain; border-radius:10px;" alt="" onerror="this.style.display='none'">
           </div>`
        : `<div style="width:100%; height:320px; display:flex; align-items:center; justify-content:center; font-size:48px; background:var(--bg-elevated); border-radius:10px;">🖼</div>`;

    const tags = (item.tags || []).map(t => `<span class="chip">${_esc(t)}</span>`).join('');
    const materials = (item.materials || []).map(m => `<span class="mini-chip">${_esc(m)}</span>`).join('');

    const stockLabel = item.stock > 0 ? `Disponibile (${item.stock})` : 'Esaurito';
    const stockClass = item.stock > 5 ? 'available' : (item.stock > 0 ? 'low' : 'zero');

    const barcodeDisplay = _buildBarcodeDisplayHtml(item);
    const barcodesHtml = barcodeDisplay
        ? `<div style="display: inline-flex; align-items: center; gap: 6px;">${barcodeDisplay}</div>`
        : 'N/D';

    overlay.innerHTML = `
        <div style="background: var(--bg-surface); width: 94%; max-width: 1040px; max-height: 92vh; overflow-y: auto; border-radius: 16px; position: relative; display: flex; flex-direction: column; box-shadow: 0 16px 48px rgba(0,0,0,0.6); border: 1px solid var(--border-color);">
            <div style="display: flex; justify-content: space-between; align-items: center; padding: 18px 24px; border-bottom: 1px solid var(--border-color);">
                <h2 style="margin: 0; font-size: 18px; font-weight: 600;">Dettaglio Articolo</h2>
                <div style="display: flex; align-items: center; gap: 8px;">
                    <button type="button" class="close-article-modal action-btn" title="Chiudi">
                        <span class="material-symbols-rounded" style="font-size: 24px;">close</span>
                    </button>
                </div>
            </div>
            <div style="display: flex; flex-direction: row; gap: 30px; padding: 28px; flex-wrap: wrap;">
                <div style="flex: 1; text-align: center; min-width: 260px; max-width: 420px; margin: 0 auto;">
                    ${photoHtml}
                </div>
                <div style="flex: 1.2; display: flex; flex-direction: column; gap: 16px; min-width: 300px;">
                    <div>
                        <div style="font-size: 14px; color: var(--accent); font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 4px;">${_esc(item.brand_name)}</div>
                        <h1 style="margin: 0; font-size: 24px; color: var(--text-primary); line-height: 1.25;">${_esc(item.article_name)}</h1>
                    </div>

                    ${item.description ? `<div style="font-size: 14px; color: var(--text-primary);">${_esc(item.description)}</div>` : ''}
                    
                    <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 14px; background: var(--bg-app); padding: 16px; border-radius: 10px; margin-top: 4px;">
                        <div>
                            <div style="font-size: 12px; color: var(--text-muted);">Categoria</div>
                            <div style="font-weight: 500; font-size: 14px;">${item.category_name ? _esc(item.category_name) : 'N/D'}</div>
                        </div>
                        <div>
                            <div style="font-size: 12px; color: var(--text-muted);">Sotto-categoria</div>
                            <div style="font-weight: 500; font-size: 14px;">${item.sub_category_name ? _esc(item.sub_category_name) : 'N/D'}</div>
                        </div>
                        <div>
                            <div style="font-size: 12px; color: var(--text-muted);">Barcode (EAN)</div>
                            <div style="font-weight: 500; font-size: 14px; font-family: monospace;">${barcodesHtml}</div>
                        </div>
                        <div>
                            <div style="font-size: 12px; color: var(--text-muted);">Codice Fornitore</div>
                            <div style="font-weight: 500; font-size: 14px; font-family: monospace;">${item.vendor_code ? _esc(item.vendor_code) : 'N/D'}</div>
                        </div>
                        <div>
                            <div style="font-size: 12px; color: var(--text-muted);">Materiali</div>
                            <div style="display: flex; gap: 4px; flex-wrap: wrap; margin-top: 2px;">${materials || '<span style="font-size: 13px;">N/D</span>'}</div>
                        </div>
                        <div>
                            <div style="font-size: 12px; color: var(--text-muted);">Giacenza</div>
                            <div style="margin-top: 2px;"><span class="stock-badge stock-badge--${stockClass}">${stockLabel}</span></div>
                        </div>
                    </div>

                    ${item.extended_description ? `<div style="font-size: 14px; color: var(--text-secondary); white-space: pre-wrap; line-height: 1.5;">${_esc(item.extended_description)}</div>` : ''}

                    ${tags ? `<div style="display: flex; gap: 8px; flex-wrap: wrap;">${tags}</div>` : ''}
                </div>
            </div>
        </div>
    `;

    const fullPhotoEl = overlay.querySelector('.fullscreen-article-photo');
    if (fullPhotoEl && hasPhoto) {
        fullPhotoEl.addEventListener('click', (e) => {
            e.stopPropagation();
            openImageModal(photoUrl, item.article_name);
        });
    }

    overlay.style.display = 'flex';
}

let _activeCatalogPhotoModal = null;

function _closeCatalogPhotoUrlModal() {
    const modal = document.getElementById('modal-catalog-photo-url');
    if (modal) modal.classList.remove('active');
    _activeCatalogPhotoModal = null;
}

function _initCatalogPhotoUrlModalListeners() {
    const modal = document.getElementById('modal-catalog-photo-url');
    if (!modal || modal._isBound) return;
    modal._isBound = true;

    const btnConfirm = document.getElementById('btn-confirm-catalog-photo-url');
    const btnCancel = document.getElementById('btn-cancel-catalog-photo-url');
    const btnClose = document.getElementById('btn-close-catalog-photo-url');
    const input = document.getElementById('catalog-modal-photo-url-input');

    btnConfirm?.addEventListener('click', _handleConfirmCatalogPhotoUrlModal);
    btnCancel?.addEventListener('click', _closeCatalogPhotoUrlModal);
    btnClose?.addEventListener('click', _closeCatalogPhotoUrlModal);

    modal.addEventListener('click', (e) => {
        if (e.target === modal) _closeCatalogPhotoUrlModal();
    });

    input?.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            e.preventDefault();
            _handleConfirmCatalogPhotoUrlModal();
        } else if (e.key === 'Escape') {
            e.preventDefault();
            _closeCatalogPhotoUrlModal();
        }
    });
}

function _openCatalogPhotoUrlModal(mode, article) {
    _initCatalogPhotoUrlModalListeners();
    _activeCatalogPhotoModal = { mode, article };

    const modal = document.getElementById('modal-catalog-photo-url');
    if (!modal) return;

    const input = document.getElementById('catalog-modal-photo-url-input');
    const errEl = document.getElementById('catalog-modal-photo-url-error');
    const btnConfirm = document.getElementById('btn-confirm-catalog-photo-url');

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

async function _handleConfirmCatalogPhotoUrlModal() {
    if (!_activeCatalogPhotoModal) return;
    const { mode, article } = _activeCatalogPhotoModal;
    const input = document.getElementById('catalog-modal-photo-url-input');
    const errEl = document.getElementById('catalog-modal-photo-url-error');
    const btnConfirm = document.getElementById('btn-confirm-catalog-photo-url');

    const url = input ? input.value.trim() : '';
    if (!url) {
        if (errEl) {
            errEl.textContent = 'Inserisci un URL valido prima di applicare.';
            errEl.style.display = 'block';
        }
        return;
    }

    if (errEl) errEl.style.display = 'none';
    if (btnConfirm) {
        btnConfirm.disabled = true;
        btnConfirm.textContent = 'Download in corso...';
    }

    const colorInputId = mode === 'mobile' ? 'mob-art-color' : 'edit-article-color';
    const color = document.getElementById(colorInputId)?.value.trim() || (article.colors && article.colors.length > 0 ? article.colors[0] : '');

    try {
        const res = await api.setCatalogPhotoUrl(article.blueprint_id, url, color);
        if (res && res.photo_id) {
            api.invalidatePhotoCache(res.photo_id);
            article.photo_id = res.photo_id;
            _updateArticlePhotoPreview(mode, res.photo_id, true);
            _closeCatalogPhotoUrlModal();
            _showToast('Foto impostata con successo!');
            await _refreshWarehouseView();
        }
    } catch (err) {
        if (errEl) {
            errEl.textContent = `Errore: ${err.message || "Impossibile scaricare la foto dall'URL."}`;
            errEl.style.display = 'block';
        }
        if (btnConfirm) {
            btnConfirm.disabled = false;
            btnConfirm.textContent = 'Applica Foto';
        }
    }
}
