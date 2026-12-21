const TOAST_VARIANTS = {
  success: { cls: 'success', icon: 'bi-check-circle-fill', role: 'status', autohide: true, delay: 5000 },
  error: { cls: 'danger', icon: 'bi-exclamation-circle-fill', role: 'alert', autohide: false, delay: 0 },
  danger: { cls: 'danger', icon: 'bi-exclamation-circle-fill', role: 'alert', autohide: false, delay: 0 },
  warning: { cls: 'warning', icon: 'bi-exclamation-triangle-fill', role: 'alert', autohide: true, delay: 6000 },
  info: { cls: 'info', icon: 'bi-info-circle-fill', role: 'status', autohide: true, delay: 5000 },
};

function getToastContainer() {
  let container = document.getElementById('syncaToastContainer');
  if (!container) {
    container = document.createElement('div');
    container.id = 'syncaToastContainer';
    container.className = 'synca-toast-container';
    container.setAttribute('aria-live', 'polite');
    container.setAttribute('aria-atomic', 'true');
    document.body.appendChild(container);
  }
  return container;
}

function wireToastDismiss(toastEl, { autohide, delay, removeOnHide = false }) {
  const removeNode = () => {
    if (removeOnHide) {
      toastEl.remove();
    }
  };

  if (window.bootstrap?.Toast) {
    const instance = window.bootstrap.Toast.getOrCreateInstance(toastEl, {
      autohide,
      delay: autohide ? delay : 5000,
    });
    if (removeOnHide) {
      toastEl.addEventListener('hidden.bs.toast', removeNode, { once: true });
    }
    instance.show();
    return;
  }

  // Minimal fallback when Bootstrap JS is unavailable.
  const closeBtn = toastEl.querySelector('[data-bs-dismiss="toast"]');
  if (closeBtn) {
    closeBtn.addEventListener('click', () => {
      toastEl.classList.remove('show');
      removeNode();
    });
  }
  if (autohide && delay > 0) {
    window.setTimeout(() => {
      toastEl.classList.remove('show');
      removeNode();
    }, delay);
  }
}

export function initToasts() {
  const toasts = document.querySelectorAll('[data-synca-toast]');
  toasts.forEach((toastEl) => {
    if (toastEl.dataset.toastInitialized === 'true') {
      return;
    }
    toastEl.dataset.toastInitialized = 'true';
    const autohide = toastEl.dataset.bsAutohide !== 'false';
    const parsedDelay = parseInt(toastEl.dataset.bsDelay || '5000', 10);
    const delay = Number.isFinite(parsedDelay) ? parsedDelay : 5000;
    wireToastDismiss(toastEl, { autohide, delay, removeOnHide: false });
  });
}

export function showAlert(message, level = 'info', options = {}) {
  const config = TOAST_VARIANTS[level] || TOAST_VARIANTS.info;
  const autohide = options.autoHide !== undefined ? options.autoHide : config.autohide;
  const delay = options.delay !== undefined ? options.delay : config.delay || 5000;

  const container = getToastContainer();

  const toastEl = document.createElement('div');
  toastEl.className = `toast synca-toast synca-toast--${config.cls}`;
  toastEl.setAttribute('role', config.role);
  toastEl.setAttribute('aria-live', config.cls === 'danger' ? 'assertive' : 'polite');
  toastEl.setAttribute('aria-atomic', 'true');

  const bodyEl = document.createElement('div');
  bodyEl.className = 'synca-toast-body';

  const iconEl = document.createElement('i');
  iconEl.className = `bi ${config.icon} synca-toast-icon`;
  iconEl.setAttribute('aria-hidden', 'true');

  const messageEl = document.createElement('div');
  messageEl.className = 'synca-toast-message';
  messageEl.textContent = message;

  const closeBtn = document.createElement('button');
  closeBtn.type = 'button';
  closeBtn.className = 'btn-close';
  closeBtn.setAttribute('data-bs-dismiss', 'toast');
  closeBtn.setAttribute('aria-label', 'Close notification');

  bodyEl.appendChild(iconEl);
  bodyEl.appendChild(messageEl);
  bodyEl.appendChild(closeBtn);
  toastEl.appendChild(bodyEl);
  container.appendChild(toastEl);

  wireToastDismiss(toastEl, { autohide, delay, removeOnHide: true });

  return toastEl;
}

export function initAlertBridge() {
  if (typeof window !== 'undefined' && !window.showAlert) {
    window.showAlert = showAlert;
  }
}

initAlertBridge();
