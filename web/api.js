let operatorToken = '';

export function readContext(path, context = {}) {
  const url = new URL(path, location.origin);
  for (const name of ['core_release_id', 'evidence_release_id', 'identity_release_id', 'text_release_id']) {
    if (context[name]) url.searchParams.set(name, context[name]);
  }
  return url.href;
}

export async function api(path, options = {}, timeout = 30000) {
  const url = readContext(path, options.readContext);
  if (new URL(url).origin !== location.origin) throw new Error('请求地址不受支持。');
  const { headers, operator, readContext: context, ...request } = options;
  async function send() {
    try {
      return await fetch(url, {
        ...request,
        cache: 'no-store',
        signal: AbortSignal.timeout(timeout),
        headers: {
          Accept: 'application/json',
          ...(operator && operatorToken ? { Authorization: `Bearer ${operatorToken}` } : {}),
          ...headers
        }
      });
    } catch (error) {
      throw new Error(error.name === 'TimeoutError' ? '请求超时，请稍后再试。' : '暂时无法连接服务。');
    }
  }
  let response = await send();
  if (operator && response.status === 401) {
    operatorToken = window.prompt('请输入操作令牌')?.trim() || '';
    if (operatorToken) response = await send();
  }
  const data = await response.json().catch(() => null);
  if (response.ok && data !== null) return data;
  const detail = typeof data?.detail === 'string' ? data.detail : '请求未能完成，请核对输入后重试。';
  throw Object.assign(new Error(detail), { status: response.status });
}
