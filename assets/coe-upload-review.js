(() => {
  const form = document.querySelector('[data-coe-review-confirmation]');
  if (!form) return;

  const alert = form.querySelector('[data-coe-review-error]');
  const unavailable = '暂时无法确认保存结果。已保留本页录入内容，请重试本批次。';
  let submitting = false;

  form.addEventListener('submit', async event => {
    if (submitting) {
      event.preventDefault();
      return;
    }
    if (event.submitter?.hasAttribute('formaction')) return;
    event.preventDefault();

    const body = new URLSearchParams(new FormData(form));
    submitting = true;
    form.setAttribute('aria-busy', 'true');
    alert.hidden = true;
    try {
      const response = await fetch(form.action, {
        method: 'POST',
        headers: { Accept: 'application/json' },
        body,
      });
      if (response.redirected || !response.headers.get('Content-Type')?.includes('application/json')) {
        throw new Error(response.redirected || response.status === 403
          ? '会话或权限已变化。已保留本页录入内容，请核对登录状态后重试。'
          : unavailable);
      }

      const result = await response.json();
      if (!response.ok) throw new Error(result.message || unavailable);
      if (!result.redirect) throw new Error(unavailable);
      const destination = new URL(result.redirect, location.href);
      if (result.message) {
        destination.searchParams.set('message', result.message);
        destination.searchParams.set('kind', 'success');
      }
      location.assign(destination.href);
    } catch (error) {
      alert.textContent = error.message && error.name === 'Error' ? error.message : unavailable;
      alert.hidden = false;
      alert.scrollIntoView({ block: 'nearest' });
      submitting = false;
      form.removeAttribute('aria-busy');
    }
  });
})();
