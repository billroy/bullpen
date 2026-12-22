// English speech only. Keep display text, stored templates and wire payloads intact.
(() => {
  const small = 'zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen'.split(' ');
  const tens = ['', '', 'twenty', 'thirty', 'forty', 'fifty', 'sixty', 'seventy', 'eighty', 'ninety'];
  const digits = value => Array.from(value, ch => small[Number(ch)]).join(' ');

  function number(value) {
    // Spell identifiers with leading zeros or many digits without rounding.
    if (/^0\d/.test(value) || value.length > 6) return digits(value);
    const n = Number(value);
    if (n < 20) return small[n];
    const base = n >= 1000 ? 1000 : n >= 100 ? 100 : 10;
    const count = Math.floor(n / base);
    const head = base === 10 ? tens[count] : number(String(count)) + (base === 100 ? ' hundred' : ' thousand');
    return n % base ? head + ' ' + number(String(n % base)) : head;
  }

  // Restrict spelling to known initialisms so ordinary words retain their pronunciation.
  const initials = new Set([
    'AI', 'API', 'AWS', 'CD', 'CI', 'CLI', 'CPU', 'CSS', 'CSV', 'DB', 'DNS', 'GPU',
    'HTML', 'HTTP', 'HTTPS', 'ID', 'IP', 'JS', 'JSX', 'LLM', 'MCP', 'ML', 'NPM',
    'OS', 'PDF', 'RPC', 'SDK', 'SQL', 'SSH', 'SSL', 'TCP', 'TLS', 'TS', 'TSX',
    'TTS', 'UI', 'URI', 'URL', 'UUID', 'UX', 'VM', 'XML',
  ]);
  // In a sequence of letters Paradee otherwise treats A as the article "a".
  const spell = word => Array.from(word, c => c === 'A' ? 'Ay' : c).join(' ');
  const terms = new Map(Object.entries({
    PR: 'pull request', PRs: 'pull requests', pytest: 'pie test', PyTest: 'pie test',
    GitHub: 'Git Hub', GitLab: 'Git Lab', JSON: 'Jason', json: 'Jason',
    npm: 'N P M', src: 'source', py: 'pie', md: 'markdown', api: 'Ay P I',
    txt: 'text', yaml: 'yam el', yml: 'yam el', YAML: 'yam el', WASM: 'wasm',
  }));

  function word(part, identifier) {
    if (/^\d+$/.test(part)) return number(part);
    if (terms.has(part)) return terms.get(part);
    const upper = part.toUpperCase();
    if (initials.has(upper) && (identifier || part === upper || upper === 'TTS' || upper === 'MCP')) {
      return spell(upper);
    }
    return part;
  }

  function technicalToken(token) {
    if (terms.has(token)) return terms.get(token);
    if (/^[\d./-]+$/.test(token) || /^(?:[a-z]\.)+[a-z]$/i.test(token)) return token;
    if (/^[A-Z]+s$/.test(token) && initials.has(token.slice(0, -1))) {
      return spell(token.slice(0, -1)) + 's';
    }
    if (/^[A-Z][A-Z0-9]+-\d+$/.test(token)) {
      const [key, id] = token.split('-');
      const prefix = /^[A-Z]{2,3}$/.test(key) && !terms.has(key) ? spell(key) : word(key, true);
      return prefix + ' ' + number(id);
    }
    const split = token.replace(/([a-z])([A-Z])/g, '$1 $2').replace(/([A-Z])([A-Z][a-z])/g, '$1 $2');
    const identifier = /[_. /-]/.test(split);
    if (!identifier) return word(token, false);
    const expanded = split.replace(/[A-Za-z0-9]+/g, part => word(part, true));
    if (expanded === token && /^[a-z]+(-[a-z]+)+$/i.test(token)) return token;
    return expanded
      .replace(/[_-]+/g, ' ').replaceAll('/', ' slash ').replaceAll('.', ' dot ');
  }

  function address(raw) {
    // Never read URL credentials, query values or fragments aloud.
    const tail = raw.match(/[.,!?;:)]*$/)[0];
    try {
      const url = new URL(raw.slice(0, raw.length - tail.length));
      const path = url.pathname.replace(/\/$/, '');
      return url.hostname + (url.port ? ' port ' + url.port : '') + path + tail;
    } catch {
      return 'link' + tail;
    }
  }

  const units = new Map(Object.entries({
    ms: 'millisecond', s: 'second', min: 'minute', MB: 'megabyte', GB: 'gigabyte',
    KB: 'kilobyte', TB: 'terabyte',
  }));

  window.normalizeSpeechText = input => String(input ?? '')
    .replace(/```[\s\S]*?(?:```|$)/g, ' Code block omitted. ')
    .replace(/!?\[([^\]\n]+)\]\([^\n)]*\)/g, '$1')
    .replace(/https?:\/\/[^\s<>`]+/gi, address)
    .replace(/^[ \t]*(?:#{1,6}|[-*+>])\s+/gm, '')
    .replace(/`|\*\*|__|~~/g, ' ')
    .replace(/\bC\+\+/g, 'C plus plus').replace(/\bC#(?!\d)/g, 'C sharp')
    .replace(/\b(PR|pull request|issue|ticket|build)(?:\s*#\s*|\s+)(\d+)\b(?!\.\d)/gi,
      (_, label, id) => (label.toLowerCase() === 'pr' ? 'Pull request' : label) + ' ' + number(id))
    .replace(/#(\d+)\b/g, (_, id) => ' number ' + number(id))
    .replace(/\bworker[_-](\d+)\b/gi, (_, id) => 'worker ' + number(id.replace(/^0+(?=\d)/, '')))
    .replace(/\b(localhost|(?:\d{1,3}\.){3}\d{1,3}):(\d{1,5})\b/gi, '$1 port $2')
    .replace(/\bport\s+(\d{2,5})\b/gi, (_, port) => 'port ' + digits(port))
    .replace(/\b(\d+(?:\.\d+)?)(ms|min|s|KB|MB|GB|TB)\b/g,
      (_, n, unit) => n + ' ' + units.get(unit) + (Number(n) === 1 ? '' : 's'))
    .replace(/\b(?:v|version\s+)(\d+(?:\.\d+)*)\b/gi, (_, version) => 'version ' + version.split('.').map(number).join(' point '))
    .replace(/\b(?:\d{1,3}\.){3}\d{1,3}\b/g, ip => ip.split('.').map(number).join(' dot '))
    .replace(/[A-Za-z0-9]+(?:[._/-][A-Za-z0-9]+)*/g, technicalToken)
    .replace(/\s+/g, ' ').replace(/ +([.,!?;:])/g, '$1').trim();
})();
