<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no" />
  <title>DotaStat Mini App</title>
  <script src="https://telegram.org"></script>
  <style>
    :root { --bg: #0d1117; --card: #161b22; --accent: #ff4c29; --win: #2ea043; --lose: #da3633; --text: #f0f6fc; --muted: #8b949e; --border: #30363d; }
    * { box-sizing: border-box; }
    body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: var(--bg); color: var(--text); padding: 14px; }
    .header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px; }
    .logo { font-size: 21px; font-weight: 800; letter-spacing: 0.4px; }
    .logo span { color: var(--accent); }
    .search-box { display: flex; gap: 8px; margin-bottom: 14px; }
    input { flex: 1; background: var(--card); border: 1px solid var(--border); color: #fff; padding: 11px 12px; border-radius: 10px; font-size: 14px; outline: none; }
    button { background: var(--accent); border: none; color: #fff; font-weight: 700; padding: 11px 16px; border-radius: 10px; cursor: pointer; font-size: 14px; }
    .tabs { display: flex; gap: 8px; margin-bottom: 14px; }
    .tab { flex: 1; background: var(--card); border: 1px solid var(--border); text-align: center; padding: 9px; border-radius: 9px; font-size: 13px; color: var(--muted); cursor: pointer; }
    .tab.active { background: #21262d; color: #fff; border-color: #58a6ff; font-weight: 600; }
    .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 12px; margin-bottom: 10px; border-left: 4px solid #30363d; }
    .card.win { border-left-color: var(--win); }
    .card.lose { border-left-color: var(--lose); }
    .row { display: flex; justify-content: space-between; align-items: center; gap: 10px; }
    .hero-info { display: flex; align-items: center; gap: 10px; }
    .hero-img { width: 46px; height: 26px; border-radius: 5px; object-fit: cover; background: #21262d; }
    .hero { font-weight: 700; font-size: 15px; }
    .badge { font-size: 11px; font-weight: 700; padding: 3px 8px; border-radius: 6px; white-space: nowrap; }
    .badge.win { background: rgba(46, 160, 67, 0.18); color: #3fb950; }
    .badge.lose { background: rgba(218, 54, 51, 0.18); color: #f85149; }
    .stats { font-size: 13px; color: var(--muted); margin-top: 8px; }
    .stats b { color: var(--text); }
    .mistake { background: rgba(255, 76, 41, 0.12); border: 1px solid rgba(255, 76, 41, 0.35); padding: 8px 10px; border-radius: 8px; font-size: 12px; margin-top: 8px; color: #ffcabd; }
    .loader { text-align: center; color: var(--muted); padding: 28px 12px; font-size: 14px; }
  </style>
</head>
<body>
  <div class="header">
    <div class="logo">Dota<span>Stat</span></div>
    <div style="font-size:12px;color:var(--muted)">OpenDota Live</div>
  </div>
  <div class="search-box">
    <input id="accInput" type="number" placeholder="Ваш Account ID (например, 1288113030)" />
    <button onclick="loadMatches()">Найти</button>
  </div>
  <div class="tabs">
    <div class="tab active" id="tabMatches" onclick="switchTab('matches')">Последние матчи</div>
    <div class="tab" id="tabMeta" onclick="switchTab('meta')">Мета патча</div>
  </div>
  <div id="content"><div class="loader">Введите ваш Account ID из Dota 2 выше</div></div>

  <script>
    const tg = window.Telegram?.WebApp;
    if (tg) { tg.ready(); tg.expand(); }

    const API_BASE = 'https://' + 'https://opendota.com';
    const IMG_BASE = 'https://' + 'https://steamstatic.com';
    let heroesCache = null;

    async function getHeroes() {
      if (heroesCache) return heroesCache;
      const res = await fetch(`${API_BASE}/heroStats`);
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const list = await res.json();
      heroesCache = {};
      list.forEach(h => { heroesCache[h.id] = h; });
      return heroesCache;
    }

    function fmtTime(sec) {
      const m = Math.floor(sec / 60);
      const s = sec % 60;
      return `${m}:${s < 10 ? '0' : ''}${s}`;
    }

    const params = new URLSearchParams(window.location.search);
    const initialAcc = params.get('acc') || localStorage.getItem('dotastat_acc');
    if (initialAcc) {
      document.getElementById('accInput').value = initialAcc;
      loadMatches();
    }

    function switchTab(tab) {
      document.getElementById('tabMatches').classList.toggle('active', tab === 'matches');
      document.getElementById('tabMeta').classList.toggle('active', tab === 'meta');
      if (tab === 'matches') loadMatches();
      else loadMeta();
    }

    async function loadMatches() {
      const acc = document.getElementById('accInput').value.trim();
      const box = document.getElementById('content');
      if (!acc) { box.innerHTML = '<div class="loader">Укажите числовой Account ID</div>'; return; }
      localStorage.setItem('dotastat_acc', acc);
      box.innerHTML = '<div class="loader">Загружаем матчи из OpenDota...</div>';
      try {
        const [heroes, res] = await Promise.all([
          getHeroes(),
          fetch(`${API_BASE}/players/${acc}/recentMatches`)
        ]);
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const matches = await res.json();
        if (!Array.isArray(matches) || !matches.length) {
          box.innerHTML = '<div class="loader">Матчи не найдены. Проверьте ID и включённую в Dota 2 галочку «Общедоступная история матчей».</div>';
          return;
        }
        box.innerHTML = matches.slice(0, 12).map(m => {
          const h = heroes[m.hero_id] || {};
          const name = h.localized_name || 'Герой';
          const shortName = (h.name || '').replace('npc_dota_hero_', '');
          const imgUrl = shortName ? `${IMG_BASE}${shortName}.png` : '';
          const won = (m.player_slot < 128) === m.radiant_win;
          const durMin = Math.max(m.duration / 60, 1);
          let tip = '';
          if (m.deaths / durMin >= 0.28) tip = `Частые смерти (${m.deaths} за ${Math.floor(durMin)} мин) — проверь позиционку и вижен.`;
          else if (m.last_hits / durMin < 4.5 && durMin >= 20) tip = `Низкий темп фарма (${m.last_hits} CS) — теряется золото между пачками крипов.`;

          return `
            <div class="card ${won ? 'win' : 'lose'}">
              <div class="row">
                <div class="hero-info">
                  ${imgUrl ? `<img class="hero-img" src="${imgUrl}" alt="">` : ''}
                  <div class="hero">${name}</div>
                </div>
                <div class="badge ${won ? 'win' : 'lose'}">${won ? 'Победа' : 'Поражение'} • ${fmtTime(m.duration)}</div>
              </div>
              <div class="stats">K/D/A: <b>${m.kills}/${m.deaths}/${m.assists}</b> • CS: <b>${m.last_hits}</b> • GPM: <b>${m.gold_per_min}</b></div>
              ${tip ? `<div class="mistake">⚠️ ${tip}</div>` : ''}
            </div>
          `;
        }).join('');
      } catch (e) {
        box.innerHTML = `<div class="loader">Ошибка OpenDota (${e.message}). Попробуйте через 10 секунд.</div>`;
      }
    }

    async function loadMeta() {
      const box = document.getElementById('content');
      box.innerHTML = '<div class="loader">Загружаем актуальный тир-лист...</div>';
      try {
        const heroes = await getHeroes();
        const ranked = Object.values(heroes)
          .map(h => {
            const picks = (h['7_pick'] || 0) + (h['8_pick'] || 0);
            const wins = (h['7_win'] || 0) + (h['8_win'] || 0);
            return { name: h.localized_name, raw: (h.name || '').replace('npc_dota_hero_', ''), picks, wr: picks >= 50 ? (wins / picks) * 100 : 0 };
          })
          .filter(x => x.picks >= 50)
          .sort((a, b) => b.wr - a.wr)
          .slice(0, 15);

        box.innerHTML = ranked.map((h, i) => `
          <div class="card">
            <div class="row">
              <div class="hero-info">
                <img class="hero-img" src="${IMG_BASE}${h.raw}.png" alt="">
                <div class="hero">#${i + 1} ${h.name}</div>
              </div>
              <div class="badge win">${h.wr.toFixed(1)}% WR</div>
            </div>
            <div class="stats">Матчей на высоких рангах: <b>${h.picks}</b></div>
          </div>
        `).join('');
      } catch (e) {
        box.innerHTML = `<div class="loader">Ошибка загрузки меты (${e.message})</div>`;
      }
    }
  </script>
</body>
</html>
