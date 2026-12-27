// Escape text before inserting it as HTML (server messages, invoice data).
function esc(v) {
    return String(v == null ? '' : v).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

// Lower case without diacritics, so 'losos' finds 'Łosoś'.
function foldText(s) {
    return String(s).toLowerCase().normalize('NFD').replace(/[\u0300-\u036f]/g, '').replace(/ł/g, 'l');
}

/* <select data-search>: a search box above a long list. The options are rebuilt, not hidden,
   because phone pickers ignore hidden options. */
document.querySelectorAll('select[data-search]').forEach(select => {
    const all = [...select.options];
    const box = document.createElement('input');
    box.type = 'search';
    box.className = 'form-control';
    box.placeholder = 'Пошук…';
    box.style.marginBottom = '4px';
    select.before(box);
    box.addEventListener('keydown', e => { if (e.key === 'Enter') e.preventDefault(); });
    box.addEventListener('input', () => {
        const q = foldText(box.value.trim());
        const chosen = select.value;
        const found = all.filter(o => o.value && foldText(o.textContent).includes(q));
        select.replaceChildren(...all.filter(o => !o.value || found.includes(o)));
        // one match is the answer; otherwise keep the choice only if it is still listed
        select.value = found.length === 1 ? found[0].value : (found.some(o => o.value === chosen) ? chosen : '');
        select.dispatchEvent(new Event('change'));
    });
});

/* Universal confirmation modal */
function openModal(options) {
    const modal = document.getElementById('confirm-modal');
    const form = document.getElementById('modal-form');
    document.getElementById('modal-title').textContent = options.title || '⚠️ Підтвердження';
    document.getElementById('modal-name').textContent = options.name || '';
    const details = document.getElementById('modal-details');
    const warning = document.getElementById('modal-warning');
    const submitBtn = document.getElementById('modal-submit-btn');
    details.style.display = 'none';
    warning.style.display = 'none';
    if (options.details) {
        details.innerHTML = options.details;
        details.style.display = 'block';
    }
    if (options.warning) {
        warning.textContent = options.warning;
        warning.style.display = 'block';
    }
    submitBtn.textContent = options.buttonText || 'Видалити';
    form.action = options.action;
    modal.classList.add('open');
}

function closeModal() {
    document.getElementById('confirm-modal').classList.remove('open');
}

document.getElementById('confirm-modal').addEventListener('click', function(e) {
    if (e.target === this) closeModal();
});

/* Delete ingredient modal (with dependency loading) */
function openDeleteModal(ingredientId) {
    openModal({
        title: '⚠️ Видалити інгредієнт?',
        name: 'Завантаження...',
        action: '/ingredients/delete/' + ingredientId,
    });
    fetch('/api/ingredient/' + ingredientId + '/deps')
        .then(r => r.json())
        .then(d => {
            document.getElementById('modal-name').textContent = d.name;
            const all = [...d.recipes, ...d.sub_recipes.map(s => '🔧 ' + s)];
            if (all.length > 0) {
                document.getElementById('modal-details').innerHTML =
                    '<strong>Використовується в:</strong><br>' + all.map(n => '<span>' + esc(n) + '</span>').join(' ');
                document.getElementById('modal-details').style.display = 'block';
                document.getElementById('modal-warning').textContent =
                    'Цей інгредієнт буде видалений з усіх рецептів і напівфабрикатів!';
                document.getElementById('modal-warning').style.display = 'block';
            }
        });
}

/* Simple confirm modal for any delete action */
function confirmDelete(action, name) {
    openModal({
        title: '⚠️ Видалити?',
        name: name || '',
        action: action,
        buttonText: 'Видалити',
    });
}

/* Sync polling (admin only) */
if (document.getElementById('sync-btn')) {
    (function() {
        const el = document.getElementById('sync-status');
        const btn = document.getElementById('sync-btn');
        if (!el) return;
        let polling = null;
        let syncing = false;

        function check() {
            fetch('/api/sync-status').then(r => r.json()).then(d => {
                if (d.status === 'running') {
                    el.innerHTML = '<span style="color:#fbbf24;">⏳ Синхронізація...</span>';
                    btn.disabled = true;
                    btn.style.opacity = '.5';
                    if (!polling) polling = setInterval(check, 3000);
                } else if (d.status === 'done' && syncing) {
                    syncing = false;
                    el.innerHTML = '<span style="color:#34d399;">✓ ' + esc(d.message) + '</span>';
                    btn.disabled = false;
                    btn.style.opacity = '1';
                    if (polling) { clearInterval(polling); polling = null; }
                    setTimeout(function() { window.location.reload(); }, 2000);
                } else if (d.status === 'done' && !syncing) {
                    if (d.refreshed_short) {
                        el.innerHTML = '<span style="color:rgba(255,255,255,.55); font-size:.75em;">Дані ' + esc(d.refreshed_short) + '</span>';
                    }
                } else if (d.status === 'error') {
                    syncing = false;
                    el.innerHTML = '<span style="color:#f87171;">✗ ' + esc(d.message.substring(0, 60)) + '</span>';
                    btn.disabled = false;
                    btn.style.opacity = '1';
                    if (polling) { clearInterval(polling); polling = null; }
                } else {
                    if (d.refreshed_short) {
                        el.innerHTML = '<span style="color:rgba(255,255,255,.55); font-size:.75em;">Дані ' + esc(d.refreshed_short) + '</span>';
                    }
                    btn.disabled = false;
                    btn.style.opacity = '1';
                }
            }).catch(() => {});
        }

        check();

        document.querySelector('form[action="/sync"]').addEventListener('submit', function(e) {
            e.preventDefault();
            syncing = true;
            el.innerHTML = '<span style="color:#fbbf24;">⏳ Запуск синку...</span>';
            btn.disabled = true;
            btn.style.opacity = '.5';
            fetch('/sync', { method: 'POST', redirect: 'manual' }).then(() => {
                polling = setInterval(check, 3000);
            });
        });
    })();
}
