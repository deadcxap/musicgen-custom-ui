"use strict";

function initSettingsTabs(loadSound) {
  const dialog = el("settings-dialog");
  const soundTab = el("settings-sound-tab");
  const twitchTab = el("settings-twitch-tab");
  const botTab = el("settings-streamerbot-tab");
  const botPath = "/api/integrations/streamerbot";
  const twitchPath = "/api/integrations/twitch";
  const rewardForm = el("twitch-reward-form");
  const rewardFields = el("twitch-reward-fields");
  const oauthResults = {
    connected: "Канал Twitch подключён.",
    denied: "Подключение Twitch отменено.",
    expired: "Срок подтверждения истёк. Подключите Twitch снова.",
    conflict: "Проверьте, к какой студии и каналу привязан текущий аккаунт Twitch.",
    error: "Twitch не подтвердил разрешение на управление наградами.",
  };
  const browserUrl = new URL(window.location.href);
  const oauthResult = browserUrl.searchParams.get("twitch");
  let oauthMessage = Object.hasOwn(oauthResults, oauthResult) ? oauthResults[oauthResult] : "";
  let visitedTabs;
  el("streamerbot-endpoint").value = new URL(botPath + "/events", window.location.origin).href;
  function showKey(token = "") {
    el("streamerbot-key").value = token;
    el("streamerbot-key-label").hidden = !token;
    el("streamerbot-key-hint").hidden = !token;
  }
  async function loadBot() {
    const visit = visitedTabs;
    const bot = await api(botPath);
    if (!dialog.open || visit !== visitedTabs) return;
    el("streamerbot-issue").textContent = bot.enabled ? "Заменить ключ" : "Выпустить ключ";
    el("streamerbot-issue").hidden = false;
    el("streamerbot-revoke").hidden = !bot.enabled;
    el("streamerbot-status").textContent = bot.last_seen
      ? "Последняя заявка " + new Date(bot.last_seen * 1000).toLocaleString("ru-RU")
      : bot.enabled ? "Ключ активен. Ожидаем первую заявку." : "Выпустите ключ для подключения бота.";
  }
  function showReward(reward, twitch) {
    if (!reward) {
      rewardForm.reset();
    } else {
      const fields = {"title": "title", "prompt": "prompt", "cost": "cost", "color": "background_color",
                      "cooldown": "cooldown", "stream-limit": "max_per_stream", "user-limit": "max_per_user"};
      for (const [id, field] of Object.entries(fields)) el("twitch-" + id).value = reward[field] ?? "";
      el("twitch-enabled").checked = Boolean(reward.enabled || twitch.enable_pending);
      el("twitch-paused").checked = Boolean(reward.paused);
    }
    el("twitch-icon-row").hidden = !reward;
    const icon = el("twitch-icon");
    const url = reward?.icon;
    icon.hidden = typeof url !== "string" || !/^https:\/\//i.test(url);
    if (icon.hidden) icon.removeAttribute("src");
    else icon.src = url;
    el("twitch-dashboard").href = "https://dashboard.twitch.tv/u/" + encodeURIComponent(twitch.login || "") +
      "/viewer-rewards/channel-points";
    el("twitch-save").textContent = reward ? "Сохранить награду" : "Создать награду";
  }
  async function loadTwitch() {
    const visit = visitedTabs;
    const twitch = await api(twitchPath);
    if (!dialog.open || visit !== visitedTabs) return;
    el("twitch-connect").hidden = !twitch.configured;
    el("twitch-connect").textContent = twitch.login ? "Переподключить Twitch" : "Подключить Twitch";
    el("twitch-disconnect").hidden = !twitch.connected;
    el("twitch-refresh").hidden = !twitch.configured;
    rewardForm.hidden = !twitch.connected || (twitch.reward_exists && !twitch.reward);
    let status;
    if (!twitch.configured) status = "Администратор задаёт приложение Twitch и публичный HTTPS-адрес панели.";
    else if (!twitch.connected) status = twitch.login ? "Канал " + twitch.login + " ожидает подключения." : "Подключите канал Twitch.";
    else if (!twitch.reward) status = "Канал " + twitch.login + " подключён. Настройте награду.";
    else if (twitch.reward.paused) status = "Канал " + twitch.login + " подключён. Награда на паузе.";
    else if (!twitch.reward.enabled && !twitch.enable_pending) status = "Канал " + twitch.login + " подключён. Награда выключена.";
    else if (twitch.subscribed) status = "Канал " + twitch.login + " подключён. События Twitch принимаются.";
    else status = "Канал " + twitch.login + " подключён. Ожидаем подтверждения подписок Twitch.";
    el("twitch-status").textContent = status;
    showReward(twitch.reward, twitch);
    message("twitch-error", (oauthResult !== "connected" && oauthMessage) || twitch.error);
    oauthMessage = "";
  }
  const loaders = new Map([
    [soundTab, [loadSound, "settings-error"]],
    [twitchTab, [loadTwitch, "twitch-error"]],
    [botTab, [loadBot, "streamerbot-error"]],
  ]);
  const selectTab = bindTabs(el("settings-tabs"), async tab => {
    const visit = visitedTabs;
    if (visit.has(tab)) return;
    visit.add(tab);
    const [load, errorTarget] = loaders.get(tab);
    message(errorTarget);
    try { await load(); }
    catch (error) {
      visit.delete(tab);
      if (dialog.open && visit === visitedTabs) report(error, errorTarget);
    }
  });
  function open(tab) {
    visitedTabs = new Set();
    showKey();
    for (const id of ["streamerbot-issue", "streamerbot-revoke", "twitch-connect", "twitch-disconnect",
                      "twitch-refresh", "twitch-reward-form"]) el(id).hidden = true;
    el("twitch-status").textContent = "Загружаем настройки…";
    el("streamerbot-status").textContent = "Загружаем настройки…";
    selectTab(tab);
    dialog.showModal();
    tab.focus();
  }
  async function botAction(button, operation) {
    button.disabled = true;
    message("streamerbot-error");
    try { await operation(); await loadBot(); }
    catch (error) { report(error, "streamerbot-error"); }
    finally { button.disabled = false; }
  }
  el("open-settings").addEventListener("click", () => open(soundTab));
  el("streamerbot-issue").addEventListener("click", async event => {
    const button = event.currentTarget;
    if (!el("streamerbot-revoke").hidden &&
        !await confirmAction("Заменить ключ?", "В Streamer.bot нужно будет сохранить новый ключ.", "Заменить")) return;
    const visit = visitedTabs;
    await botAction(button, async () => {
      const {token} = await api(botPath + "/key", "POST");
      if (dialog.open && visit === visitedTabs) showKey(token);
    });
  });
  el("streamerbot-revoke").addEventListener("click", async event => {
    const button = event.currentTarget;
    if (!await confirmAction("Отозвать ключ?", "Приём новых заявок через этот ключ остановится.", "Отозвать")) return;
    await botAction(button, async () => { await api(botPath + "/key", "DELETE"); showKey(); });
  });
  async function twitchAction(button, operation) {
    button.disabled = true;
    message("twitch-error");
    try { await operation(); }
    catch (error) { report(error, "twitch-error"); }
    finally { button.disabled = false; }
  }
  el("twitch-connect").addEventListener("click", event => twitchAction(event.currentTarget, async () => {
    const {url} = await api(twitchPath + "/connect", "POST");
    window.location.assign(url);
  }));
  el("twitch-disconnect").addEventListener("click", async event => {
    const button = event.currentTarget;
    if (!await confirmAction("Отключить Twitch?", "Награда будет поставлена на паузу. Открытые погашения можно закрыть в Twitch.", "Отключить")) return;
    await twitchAction(button, async () => { await api(twitchPath + "/disconnect", "POST"); await loadTwitch(); });
  });
  el("twitch-refresh").addEventListener("click", event => twitchAction(event.currentTarget, loadTwitch));
  rewardForm.addEventListener("submit", async event => {
    event.preventDefault();
    if (rewardFields.disabled) return;
    const number = id => el("twitch-" + id).valueAsNumber || null;
    const payload = {
      title: el("twitch-title").value.trim(), prompt: el("twitch-prompt").value.trim(),
      cost: number("cost"), background_color: el("twitch-color").value,
      enabled: el("twitch-enabled").checked, paused: el("twitch-paused").checked,
      cooldown: number("cooldown"), max_per_stream: number("stream-limit"), max_per_user: number("user-limit"),
    };
    rewardFields.disabled = true;
    try {
      await twitchAction(el("twitch-save"), async () => {
        await api(twitchPath + "/reward", "PUT", payload);
        await loadTwitch();
      });
    } finally { rewardFields.disabled = false; }
  });
  dialog.addEventListener("close", () => { if (!dialog.open) showKey(); });
  if (oauthMessage) {
    browserUrl.searchParams.delete("twitch");
    history.replaceState(null, "", browserUrl.href);
    open(twitchTab);
  }
}
