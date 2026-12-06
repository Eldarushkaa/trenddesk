/* TrendDesk: exchange data stays on the server; no credentials reach this client. */
'use strict';

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const icon = name => `<svg class="icon" aria-hidden="true"><use href="#i-${name}"/></svg>`;
const escapeHTML = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const numeric = value => value !== null && value !== undefined && value !== '' && Number.isFinite(Number(value)) ? Number(value) : null;
const money = (value, digits = 2) => numeric(value) === null ? '—' : Number(value).toLocaleString('en-US', {minimumFractionDigits:digits,maximumFractionDigits:digits});
const compact = (value, digits = 4) => numeric(value) === null ? '—' : Number(value).toLocaleString('en-US', {maximumFractionDigits:digits});
const signed = (value, digits = 2) => numeric(value) === null ? '—' : `${Number(value) > 0 ? '+' : ''}${money(value,digits)}`;
const percent = (value, digits = 2) => numeric(value) === null ? '—' : `${money(Number(value) * 100,digits)}%`;
const setText = (selector, text) => { const el = $(selector); if (el) el.textContent = text; };
const setTone = (el, value) => { if (!el) return; el.classList.remove('positive','negative'); const n = numeric(value); if (n !== null && n !== 0) el.classList.add(n > 0 ? 'positive' : 'negative'); };
const millis = value => { if (value === null || value === undefined || value === '') return null; const n = numeric(value); if (n !== null) return n < 1e11 ? n * 1000 : n; const parsed = Date.parse(value); return Number.isFinite(parsed) ? parsed : null; };
const dateLabel = (value, short = false) => { const time = millis(value); if (time === null) return '—'; return new Intl.DateTimeFormat('en-GB',{timeZone:'UTC',day:'2-digit',month:'short',...(short ? {} : {year:'numeric'}),hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).format(time).replace(',',''); };
const timeOnly = value => { const time = millis(value); return time === null ? '—' : new Date(time).toISOString().slice(11,19); };
const relative = value => { const timestamp = millis(value); if (timestamp === null) return 'not yet'; const secs = Math.max(0, Math.round((Date.now() + store.clockOffset - timestamp) / 1000)); return secs < 5 ? 'just now' : secs < 60 ? `${secs}s ago` : secs < 3600 ? `${Math.floor(secs/60)}m ago` : `${Math.floor(secs/3600)}h ago`; };

const store = {state:null,config:null,configVersion:null,authenticated:false,authChecked:false,page:'overview',interval:'240',source:'exchange',trades:[],exchangeTrades:[],events:[],research:null,clockOffset:0,busy:false,configDirty:false,lastUpdate:0,refreshing:false,chartRefreshing:false,activationVerified:false,activationVersion:null,activationConfig:null,activationChanged:false,activationError:'',sessionEpoch:0,explicitLogout:false};
const configLibrary = {presets:[],defaults:null,selected:'',busy:false,requestId:0,loaded:false};
const editableConfigFields=['risk_fraction','notional_cap','ema_span','momentum_bars','atr_period','atr_multiple','hold_minutes','slippage','entry_order_mode','maker_wait_seconds','retry_enabled','retry_interval_minutes','retry_direction_mode','exit_order_mode','exit_maker_wait_seconds','stop_order_mode','stop_anchor_mode','hold_clock'];
const configStrings=new Set(['entry_order_mode','retry_direction_mode','exit_order_mode','stop_order_mode','stop_anchor_mode','hold_clock']);
const executionDefaults={entry_order_mode:'maker',maker_wait_seconds:3600,retry_enabled:true,retry_interval_minutes:15,retry_direction_mode:'cancel_on_change',exit_order_mode:'maker_then_market',exit_maker_wait_seconds:900,stop_order_mode:'market',stop_anchor_mode:'eth_1m',hold_clock:'fill_time'};
const retryPolicyLabel=mode=>mode==='cancel_on_change'?'cancel on neutral / opposite':mode==='original'?'wait for original direction · alternative':'follow latest direction · alternative';
const stopAnchorLabel=mode=>mode==='eth_1m'?'ETH 1m close · completed 4h ATR':'ETH 4h close · legacy';
const holdClockLabel=mode=>mode==='fill_time'?'Exact first-fill time':'Entry-minute floor · legacy';
const policyDuration=seconds=>Number(seconds)<60?`${compact(seconds,0)} sec`:`${compact(Number(seconds)/60,2)} min`;
const accountPerformance = {range:'24h',data:null,loading:false,error:'',requestId:0,receivedAt:0,equityVisible:true,walletVisible:true};

class APIError extends Error { constructor(message,status) { super(message); this.status=status; } }
async function api(path, options = {}) {
  const requestEpoch=store.sessionEpoch;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 18000);
  try {
    const mutation=['POST','PUT','PATCH','DELETE'].includes(String(options.method||'GET').toUpperCase());
    const response = await fetch(path,{credentials:'same-origin',cache:'no-store',...options,headers:{'Accept':'application/json',...(mutation ? {'Content-Type':'application/json','X-Requested-With':'TrendDesk'} : {}),...options.headers},signal:controller.signal});
    const type = response.headers.get('content-type') || '';
    let data = null;
    if (type.includes('application/json')) data = await response.json();
    if (response.status === 401) {
      if(requestEpoch===store.sessionEpoch)showLogin();
      throw new APIError('Your session has expired. Please sign in again.',401);
    }
    if (!response.ok) {
      let message = data?.detail || data?.message || data?.error || `Request failed (${response.status}).`;
      if (Array.isArray(message)) message = message.map(item => item.msg || String(item)).join(' ');
      if (typeof message !== 'string') message = JSON.stringify(message);
      throw new APIError(message,response.status);
    }
    if (data === null) throw new APIError('The service returned an unexpected response.',response.status);
    return data;
  } catch (error) {
    if (error.name === 'AbortError') throw new APIError('The service took too long to respond. Try again.',408);
    throw error;
  } finally { clearTimeout(timeout); }
}

function toast(message,error=false) {
  const el=document.createElement('div');el.className=`toast${error?' error':''}`;el.textContent=message;$('#toasts').append(el);
  setTimeout(()=>el.remove(),error?10000:5500);
}
function showLogin() {
  store.sessionEpoch++;store.authenticated=false;store.authChecked=true;$('#auth-overlay').classList.remove('hidden');
  resetPerformance();configLibrary.requestId++;configLibrary.presets=[];configLibrary.defaults=null;configLibrary.selected='';configLibrary.loaded=false;configLibrary.busy=false;renderPresetLibrary();$('#preset-name').value='';
  $$('.workspace,.sidebar').forEach(el=>el.inert=true);
  if ($('#live-dialog').open) $('#live-dialog').close();
  connection('warning','Sign in to connect');
}
function hideLogin() { store.authenticated=true;store.authChecked=true;$('#auth-overlay').classList.add('hidden');$$('.workspace,.sidebar').forEach(el=>el.inert=false);setText('#login-error','');$('#login-password').value=''; }
function connection(status,label) { $('#connection-dot').className=`status-dot ${status}`;setText('#connection-label',label); }
function banner(text) { setText('#global-banner',text);$('#global-banner').classList.toggle('hidden',!text); }

function navigate(page) {
  const valid=['overview','trades','strategy','research'];if(!valid.includes(page)) page='overview';
  store.page=page;
  $$('.page').forEach(el=>el.classList.toggle('active',el.id===`page-${page}`));
  $$('.nav-item').forEach(el=>{ const active=el.dataset.page===page;el.classList.toggle('active',active);if(active)el.setAttribute('aria-current','page');else el.removeAttribute('aria-current'); });
  setText('#page-breadcrumb',{overview:'Overview',trades:'Trading history',strategy:'Strategy & controls',research:'Research'}[page]);
  if(page==='overview') requestAnimationFrame(()=>{Object.values(charts).forEach(chart=>chart.draw());performanceChart.draw();});
  if(store.authenticated){if(page==='overview')loadPerformance();if(page==='trades') loadTrades();if(page==='research') loadResearch();if(page==='strategy'){if(!store.configDirty)loadConfig();loadPresets();}}
}

function signalTone(direction) { return direction==='LONG' ? '' : direction==='SHORT' ? 'red' : 'neutral'; }
function sidePill(side) { const value=String(side || '—');const long=['LONG','BUY'].includes(value.toUpperCase());const short=['SHORT','SELL'].includes(value.toUpperCase());return `<span class="pill ${long?'':short?'red':'neutral'}">${escapeHTML(value)}</span>`; }
function checkRow(label,detail,ok,result) { return `<div class="signal-check"><span class="check-badge ${ok?'ok':''}">${icon(ok?'check':'close')}</span><div class="check-text"><strong>${escapeHTML(label)}</strong><small>${escapeHTML(detail)}</small></div><span class="check-result ${ok?'positive':''}">${escapeHTML(result)}</span></div>`; }

function renderState(state) {
  store.state=state;store.lastUpdate=Date.now();
  const server=millis(state.server_time);if(server!==null)store.clockOffset=server-Date.now();
  const account=state.account||{}, signal=state.signal||{}, config=state.config||store.config||{}, readiness=state.readiness||{};
  if(!store.configDirty && state.config){store.config=state.config;store.configVersion=state.config.version??state.version??store.configVersion;renderConfig();}
  if(store.configDirty&&state.config?.version!==store.configVersion){setText('#config-version',`Editor v${store.configVersion} · applied v${state.config?.version}`);setText('#config-feedback','Applied settings changed in another session. Your draft is preserved; reload applied settings before applying.');}
  const connected=account.connected===true;
  connection('ok','Workspace connected');
  const equity=numeric(account.equity);
  $('#equity').innerHTML=`${money(equity)}<small>USDT</small>`;
  setText('#equity-note',connected ? `${humanMargin(account.margin_mode)}${numeric(account.available_balance)!==null?` · ${money(account.available_balance)} available`:''}` : 'Account data unavailable');
  setText('#network-label',account.testnet===true || state.testnet===true ? 'TESTNET':'MAINNET');
  const direction=String(signal.direction||'WAITING').toUpperCase();
  setText('#signal-direction',direction==='NEUTRAL'?'Neutral':direction==='LONG'?'Long bias':direction==='SHORT'?'Short bias':'Warming up');
  $('#signal-direction').className=`metric-value signal-value ${direction==='LONG'?'positive':direction==='SHORT'?'negative':''}`;
  setText('#signal-note',signal.ready ? `Based on ${dateLabel(signal.signal_time,true)} UTC` : signal.reason||'Awaiting completed 4h candles');
  setText('#signal-pill',direction==='NEUTRAL'?'Neutral':direction==='LONG'?'Long signal':direction==='SHORT'?'Short signal':'Warming up');
  $('#signal-pill').className=`pill ${signalTone(direction)}`;
  const positions=(account.positions||[]).filter(p=>numeric(p.size)!==null&&Number(p.size)>0);
  const position=positions.find(p=>p.symbol==='ETHUSDT')||positions[0]||null;
  setText('#open-position',!connected?'—':position?`${String(position.side).toLowerCase()==='buy'?'Long':String(position.side).toLowerCase()==='sell'?'Short':position.side} ${position.symbol?.replace('USDT','')||''}`:'Flat');
  setText('#position-note',!connected?'Account data unavailable':position?`${compact(position.size)} ${position.symbol?.replace('USDT','')||''} · P&L ${signed(position.unrealisedPnl)} USDT`:'No open USDT-linear position');
  setTone($('#position-note'),position?.unrealisedPnl);
  setText('#planned-risk',percent(config.risk_fraction,1));
  setText('#risk-note',equity!==null&&numeric(config.risk_fraction)!==null?`≈ ${money(equity*Number(config.risk_fraction))} USDT before fees and gaps`:'Of equity, before fees and gaps');
  $('#risk-bar').style.width=`${Math.min(100,Math.max(0,Number(config.risk_fraction||0)*100))}%`;
  const mode=state.mode||'DISABLED',execution=state.execution||{},halted=execution.halted===true&&!execution.api_outage?.execution_hold,pending=Boolean(execution.pending||execution.protection_pending),managed=Boolean(execution.position||state.position||pending);
  const orderRecovery=Boolean(execution.order_recovery),recovering=Boolean(execution.api_outage)||orderRecovery,recoveryText=execution.api_outage?.execution_hold?'New entries are on hold. TrendDesk checks the account automatically and resumes at a future 4h decision once account and execution checks pass.':orderRecovery?'Checking the original Bybit order, its fills, and account protection. New entries wait for two fresh account checks.':'Temporary API outage. Retrying automatically; two fresh account and order checks are required before new entries become eligible. Owner pauses remain in effect.';
  const modeName=state.live_enabled ? (halted||mode==='BLOCKED')?'Live · review required':state.entries_paused?'Entries paused':recovering?(orderRecovery?'Verifying order':'API recovery'):'Live trading enabled':recovering?'Live off · verifying account':'Live trading off';
  ['#sidebar-mode','#run-state','#control-status'].forEach(selector=>{setText(selector,modeName);$(selector).className=`pill ${state.live_enabled?(state.entries_paused||mode==='BLOCKED'||recovering?'orange':''):'neutral'}`;});
  setText('#control-description',recovering?recoveryText:state.live_enabled ? state.entries_paused?'New entries are paused. Existing positions keep their protective management.':'Live execution is enabled. Completed 4h signals and configured missed-entry retries can submit orders.':'Live execution is off. Market signals and account data continue to update.');
  $('#recovery-note').classList.toggle('hidden',!halted&&!pending&&!recovering);
  setText('#recovery-note',halted?`${execution.last_error||'Execution is halted and requires review.'} ${managed?'A position or order is still being managed or reconciled. Resolve the exchange state; reactivation remains blocked until flat and reconciled.':state.live_enabled?'Once you have reviewed the cause, use Review and re-enable with a fresh typed confirmation. Resume cannot clear this halt.':'Review the previous halt before enabling again. A fresh typed confirmation acknowledges that review.'}`:recovering?recoveryText:pending?'An execution is being reconciled. New activation and resume remain blocked until its outcome is confirmed.':'');
  $$('[data-live-button]').forEach(button=>{const live=state.live_enabled===true,review=live&&halted&&!managed&&!recovering;button.disabled=(live&&!review)||managed||recovering||store.busy;button.querySelector('span').textContent=review?'Review and re-enable':live?'Live trading enabled':managed?'Awaiting reconciliation':'Enable live trading';});
  const pause=$('#pause-resume');pause.disabled=!state.live_enabled||store.busy||(state.entries_paused&&(halted||pending||orderRecovery));pause.querySelector('span').textContent=state.entries_paused?(halted?'Review required before resume':(pending||orderRecovery)?'Awaiting reconciliation':'Resume new entries'):'Pause new entries';pause.querySelector('use').setAttribute('href',state.entries_paused?'#i-play':'#i-pause');
  $('#disable-live').disabled=!state.live_enabled||store.busy;
  setText('#disable-note',managed?'Disabling blocks new entries and requests cancellation of an unfilled maker order. Position protection continues until flat; reactivation waits for reconciliation.':'Does not close positions or cancel protective orders.');
  setText('#entry-policy-label',config.entry_order_mode==='market'?'Market':'Post-only maker');
  setText('#retry-policy-label',config.entry_order_mode==='market'?'Maker entries only':config.retry_enabled===false?'Off':`Forming BTC · ${compact(config.retry_interval_minutes??15)} min`);
  setText('#signal-change-label',config.entry_order_mode==='market'?'Inactive':config.retry_direction_mode==='cancel_on_change'?(config.retry_enabled===false?'Cancel pending entry':'Cancel entry + retries'):config.retry_enabled===false?'Inactive':config.retry_direction_mode==='original'?'Original · alternative':'Latest · alternative');
  setText('#stop-anchor-label',stopAnchorLabel(config.stop_anchor_mode));
  setText('#hold-clock-label',holdClockLabel(config.hold_clock));
  setText('#exit-policy-label',config.exit_order_mode==='market'?'Immediate market':'Maker → market');
  setText('#sidebar-strategy-note',`4h signal · ${compact(Number(config.hold_minutes??4320)/60,2)}h planned exit`);
  renderExecutionFlow(state);
  setText('#strategy-fees',`${percent(account.maker_fee,3)} / ${percent(account.taker_fee,3)}`);
  updateTickers(state.tickers||{});
  renderSignal(signal);
  renderHealth(state);
  renderPosition(position,state.position);
  charts.ETHUSDT.stop=numeric(position?.stopLoss)||numeric(state.position?.stop)||null;
  charts.ETHUSDT.entry=numeric(position?.avgPrice)||numeric(state.position?.entry_price??state.position?.entry)||null;
  charts.ETHUSDT.draw();
  if(state.events){store.events=state.events;renderEvents(state.events);}
  const marketStatus=state.health?.market?.status,marketAt=millis(state.health?.market?.updated_at),accountAt=millis(account.updated_at),now=Date.now()+store.clockOffset;
  const stale=['stale','error','offline','unavailable','blocked'].includes(String(marketStatus).toLowerCase())||(marketAt!==null&&now-marketAt>30000);
  const accountStale=accountAt!==null&&now-accountAt>30000;
  if(!connected) banner('Account connection is unavailable. Displayed account values may be incomplete; live readiness is blocked.');
  else if(accountStale)banner('Account data is stale. Showing the last confirmed values; live readiness is blocked until account updates resume.');
  else if(stale)banner('Market data is not current. New entries should remain blocked until the feed recovers.');
  else if(recovering&&!halted)banner(recoveryText);
  else if(mode==='BLOCKED')banner(readiness.reasons?.length ? `Entry blocked: ${readiness.reasons.join(' · ')}` : 'Live execution is blocked by a readiness check.');
  else banner('');
  renderResearch();updateClock();
  if($('#live-dialog').open)renderLiveSummary();
}

function humanMargin(mode) { return ({ISOLATED_MARGIN:'Isolated margin',REGULAR_MARGIN:'Cross margin',PORTFOLIO_MARGIN:'Portfolio margin'})[mode]||mode||'Margin mode unavailable'; }
function updateTickers(tickers) {
  for(const [symbol,prefix] of [['BTCUSDT','btc'],['ETHUSDT','eth']]){
    const ticker=tickers[symbol]||{};
    setText(`#${prefix}-price`,numeric(ticker.lastPrice)===null?'—':`$${money(ticker.lastPrice)}`);
    const change=numeric(ticker.price24hPcnt);setText(`#${prefix}-change`,change===null?'24h change unavailable':`${signed(change*100)}% · 24h`);setTone($(`#${prefix}-change`),change);
  }
}
function renderSignal(signal) {
  if(!signal.ready){$('#signal-checks').innerHTML=`<div class="empty-inline">${escapeHTML(signal.reason||'Waiting for complete BTC and ETH candle history.')}</div>`;setText('#signal-explanation','Regular decisions require complete, aligned 4h history. A missed entry may separately retry using the forming BTC candle.');return;}
  const close=numeric(signal.btc_close),ema=numeric(signal.ema),reference=numeric(signal.momentum_reference);
  const direction=String(signal.direction||'NEUTRAL').toUpperCase();
  const isLong=direction==='LONG',isShort=direction==='SHORT';
  const emaPass=isLong?close>ema:isShort?close<ema:false;
  const momentumPass=isLong?close>reference:isShort?close<reference:false;
  const relation=(a,b)=>a===null||b===null?'unavailable':a>b?'above':a<b?'below':'equal';
  const momentumBars=Number(store.state?.config?.momentum_bars||24),momentumLabel=momentumBars===24?'BTC four-day momentum':`BTC ${momentumBars*4}-hour momentum`;
  $('#signal-checks').innerHTML=checkRow('BTC trend vs. EMA',`Close $${money(close)} · EMA $${money(ema)}`,emaPass,`${relation(close,ema)} EMA`)+checkRow(momentumLabel,`Reference $${money(reference)} · ${signed(numeric(signal.momentum_pct)===null?null:Number(signal.momentum_pct))}%`,momentumPass,`${relation(close,reference)} reference`)+checkRow('ETH volatility ready',`Simple ATR ${money(signal.atr)} · ${compact(store.state?.config?.atr_multiple||3)}× fixed stop`,numeric(signal.atr)>0,numeric(signal.atr)>0?'ATR ready':'Unavailable');
  setText('#signal-explanation',direction==='NEUTRAL'?'The conditions do not agree on a direction. The strategy waits for the next completed 4-hour candle.':`${isLong?'Long':'Short'} conditions agree. An entry still requires a flat account, valid sizing, and all execution checks. A later signal reversal does not close an existing trade.`);
}
function statusKind(status) {
  const s=String(status||'unknown').toLowerCase();
  if(['ok','ready','healthy','connected','configured','running','active','enabled','fresh','available','sent'].includes(s))return'ok';
  if(['error','failed','offline','unavailable','disconnected','delivery_failed'].includes(s))return'error';
  return'warning';
}
function renderHealth(state) {
  const health=state.health||{},checks=[];
  const labels={market:'Market feed',account:'Bybit account',engine:'Strategy engine',telegram:'Telegram alerts',history:'Candle history'};
  for(const [key,label] of Object.entries(labels)){
    const item=health[key]||{};const status=item.status||'unknown',timestamp=millis(item.updated_at),stale=['market','account'].includes(key)&&timestamp!==null&&Date.now()+store.clockOffset-timestamp>30000;
    const detail=item.message||item.detail||String(status).replaceAll('_',' ');
    checks.push(`<div class="health-row"><span class="status-dot ${stale?'warning':statusKind(status)}"></span><span>${label}</span><strong title="${escapeHTML(detail)}">${escapeHTML(stale?`Stale · ${relative(timestamp)}`:String(status).replaceAll('_',' '))}</strong></div>`);
  }
  $('#health-list').innerHTML=checks.join('');
  $('#health-dot').className=`status-dot ${Object.values(health).some(item=>statusKind(item.status)==='error')?'error':Object.values(health).some(item=>statusKind(item.status)==='warning')?'warning':'ok'}`;
  setText('#last-sync',`Account synced ${relative(state.account?.updated_at)}`);
}
function renderPosition(position,execution) {
  $('#position-detail').classList.toggle('hidden',!position);if(!position)return;
  const long=String(position.side).toUpperCase()==='BUY'||String(position.side).toUpperCase()==='LONG';
  setText('#position-side',`${long?'LONG':'SHORT'} · ${position.symbol||'ETHUSDT'}`);$('#position-side').className=`pill ${long?'':'red'}`;
  const deadline=execution?.deadline??execution?.timeout_at;
  const stats=[['Position size',`${compact(position.size)} ${position.symbol?.replace('USDT','')||''}`],['Average entry',`$${money(position.avgPrice)}`],['Protective stop',numeric(position.stopLoss)>0?`$${money(position.stopLoss)}`:'Not reported'],['Unrealized P&L',`${signed(position.unrealisedPnl)} USDT`],['Planned exit starts',deadline?`${dateLabel(deadline,true)}:${timeOnly(deadline).slice(-2)} UTC`:'Not managed here'],['Holding clock',execution?holdClockLabel(execution.hold_clock):'Not managed here'],['Stop anchor',execution?stopAnchorLabel(execution.stop_anchor_mode):'Not managed here'],['Exit policy',execution?(execution.exit_order_mode==='maker_then_market'?`Maker · ${policyDuration(execution.exit_maker_wait_seconds??900)}, then market`:'Immediate market'):'Not managed here']];
  if(execution?.deadline_conservative)stats.push(['Timing evidence','Conservative deadline · may exit before the full holding period']);
  $('#position-stats').innerHTML=stats.map(([label,value])=>`<div class="position-stat"><span>${escapeHTML(label)}</span><strong>${escapeHTML(value)}</strong></div>`).join('');
}
function updateClock() {
  const now=Date.now()+store.clockOffset;setText('#utc-clock',`${new Date(now).toISOString().slice(11,19)} UTC`);
  let next=millis(store.state?.next_decision_at||store.state?.signal?.next_decision_at);if(next===null)next=Math.ceil(now/14400000)*14400000;
  const remaining=Math.max(0,Math.floor((next-now)/1000));const h=String(Math.floor(remaining/3600)).padStart(2,'0'),m=String(Math.floor(remaining%3600/60)).padStart(2,'0'),s=String(remaining%60).padStart(2,'0');
  setText('#next-decision',`${h}:${m}:${s}`);setText('#next-decision-at',`${timeOnly(next).slice(0,5)} UTC · 4h close`);
  if(store.state){setText('#last-sync',`Account synced ${relative(store.state.account?.updated_at)}`);renderExecutionFlow(store.state);}
  if(accountPerformance.data||accountPerformance.loading)renderPerformanceStatus();
}

function populateConfig(values) {
  const cfg={...executionDefaults,...values,stop_anchor_mode:values.stop_anchor_mode??'eth_4h',hold_clock:values.hold_clock??'entry_minute'},form=$('#config-form');
  for(const key of editableConfigFields){const el=form.elements.namedItem(key);if(!el)continue;let value=cfg[key];if(key==='retry_enabled')value=String(value!==false);else if(!configStrings.has(key)){value=numeric(value);if(value!==null){if(['risk_fraction','slippage'].includes(key))value*=100;if(['hold_minutes','maker_wait_seconds','exit_maker_wait_seconds'].includes(key))value/=60;value=Number(value.toFixed(8));}}el.value=value??'';}
  store.draftExtras={fee_rate:cfg.fee_rate??store.config?.fee_rate??0.00055};
  renderMakerPolicy();
}
function renderConfig() {
  if(!store.config||store.configDirty)return;
  populateConfig(store.config);
  setText('#config-version',`Configuration v${store.configVersion??'—'}`);setText('#config-feedback','Applied settings. Changes take effect for future entries.');renderPresetLibrary();
}
function readConfigEditor() {
  const form=$('#config-form'),values={...store.draftExtras};
  for(const key of editableConfigFields){const raw=form.elements.namedItem(key).value;values[key]=key==='retry_enabled'?raw==='true':configStrings.has(key)?raw:Number(raw);}
  values.risk_fraction/=100;values.slippage/=100;
  for(const key of ['hold_minutes','maker_wait_seconds','exit_maker_wait_seconds'])values[key]=Math.round(values[key]*60);
  values.stop_order_mode='market';return values;
}
function renderMakerPolicy(){
  const cfg=readConfigEditor(),maker=cfg.entry_order_mode==='maker',monitor=maker&&cfg.retry_direction_mode==='cancel_on_change',exitMaker=cfg.exit_order_mode==='maker_then_market';
  const entry=maker?`Post-only entries wait up to ${policyDuration(cfg.maker_wait_seconds)}; unfilled quantity is cancelled, with no market fallback.`:'Entries use market orders and the account’s taker fee.';
  const retry=!maker?'Missed-entry retries apply only to maker entries.':!cfg.retry_enabled?(monitor?`New retries are off. Forming BTC still checks a pending maker entry every ${compact(cfg.retry_interval_minutes)} minutes; a neutral or opposite signal cancels it. The next new entry waits for a normal 4h decision.`:'Missed-entry retries are off.'):cfg.retry_direction_mode==='cancel_on_change'?`Forming BTC is checked every ${compact(cfg.retry_interval_minutes)} minutes, including while an entry rests. A neutral or opposite signal cancels the pending entry and ends the retry sequence until the next normal 4h decision; it cannot retry in either direction before then.`:`Alternative policy, not validated as the selected combination: after a missed entry, check forming BTC every ${compact(cfg.retry_interval_minutes)} minutes until the next 4h decision, ${cfg.retry_direction_mode==='original'?'waiting for the original direction, even if it disappears and returns':'following the latest direction, including an opposite signal'}.`;
  const anchor=cfg.stop_anchor_mode==='eth_1m'?`Each attempt uses the latest completed ETH 1m close ± ${compact(cfg.atr_multiple)}× completed 4h ATR${compact(cfg.atr_period)}; that stop is fixed for its order and resulting position.`:'Legacy stop anchor: the last completed ETH 4h close, using completed 4h ATR. The stop stays fixed for the order and position.';
  const clock=cfg.hold_clock==='fill_time'?`exactly ${compact(cfg.hold_minutes/60,2)}h after the first fill`:`${compact(cfg.hold_minutes/60,2)}h after the first-fill time rounded down to the minute (legacy)`;
  const exit=exitMaker?`At ${clock}, a maker exit gets ${policyDuration(cfg.exit_maker_wait_seconds)}; its remaining size closes at market after cancellation is confirmed.`:`The planned exit uses a market order ${clock}.`;
  setText('#maker-policy-note',`${entry} ${retry} ${anchor} ${exit} Protective stops remain immediate market orders.`);
  for(const [key,enabled] of [['maker_wait_seconds',maker],['retry_enabled',maker],['retry_interval_minutes',maker&&(cfg.retry_enabled||monitor)],['retry_direction_mode',maker&&(cfg.retry_enabled||monitor)],['exit_maker_wait_seconds',exitMaker]]){$('#config-form').elements.namedItem(key).closest('.field').classList.toggle('field-inactive',!enabled);}
}

async function loadConfig(force=false) {
  const epoch=store.sessionEpoch;
  try{const data=await api('/api/config');if(epoch!==store.sessionEpoch||!store.authenticated)return;const version=data.version??data.config?.version??null;if(numeric(version)<numeric(store.state?.config?.version))return;if(force||!store.configDirty){store.configDirty=false;store.config=data.config||data;store.configVersion=version;renderConfig();}}
  catch(error){if(error.status!==401)setText('#config-feedback',error.message);}
}
function setEditorBusy(busy){for(const el of $('#config-form').elements)el.disabled=busy||el.name==='stop_order_mode';renderPresetLibrary();}
async function saveConfig(event) {
  event.preventDefault();if(store.busy||configLibrary.busy)return;const form=event.currentTarget;if(!form.reportValidity())return;
  const values=readConfigEditor();values.expected_version=store.configVersion;
  if(values.expected_version===null||values.expected_version===undefined){toast('Load the current configuration before applying.',true);return;}
  const epoch=store.sessionEpoch;store.busy=true;setEditorBusy(true);setText('#config-feedback','Applying configuration…');
  try{const data=await api('/api/config',{method:'PUT',body:JSON.stringify(values)});if(epoch!==store.sessionEpoch||!store.authenticated)return;store.configDirty=false;store.config=data.config;store.configVersion=data.version??data.config?.version;renderConfig();setText('#preset-feedback',`Editor settings applied as configuration v${store.configVersion}. Saved configurations remain unchanged.`);toast('Parameters applied. New entries are paused; existing positions keep their original settings.');await refreshState();}
  catch(error){if(error.status!==401&&epoch===store.sessionEpoch){setText('#config-feedback',error.message);toast(error.message,true);}}
  finally{store.busy=false;setEditorBusy(false);}
}
function selectedPreset(){return configLibrary.presets.find(item=>item.id===configLibrary.selected);}
function renderPresetLibrary(){
  const select=$('#config-preset');if(!select)return;
  select.innerHTML='<option value="">'+(configLibrary.presets.length?'Choose a saved configuration':configLibrary.loaded?'No saved configurations yet':'Loading saved configurations…')+'</option>'+configLibrary.presets.map(item=>`<option value="${escapeHTML(item.id)}">${escapeHTML(item.name)}</option>`).join('');
  if(!selectedPreset())configLibrary.selected='';select.value=configLibrary.selected;
  const chosen=selectedPreset(),busy=configLibrary.busy||store.busy;
  $('#load-preset').disabled=!chosen||busy;$('#update-preset').disabled=!chosen||busy;$('#delete-preset').disabled=!chosen||busy;
  $('#create-preset').disabled=busy||!store.config;$('#load-default-config').disabled=busy||!configLibrary.defaults;select.disabled=busy;$('#preset-name').disabled=busy;
  setText('#preset-description',chosen?`Saved revision ${chosen.revision} · ${dateLabel(chosen.updated_at,true)} UTC`:'Saved settings stay here across sessions.');
}
async function loadPresets(force=false){
  if(configLibrary.busy&&!force)return;
  const epoch=store.sessionEpoch,id=++configLibrary.requestId;
  try{const data=await api('/api/config-presets');if(epoch!==store.sessionEpoch||id!==configLibrary.requestId||!store.authenticated)return;configLibrary.presets=data.presets||[];configLibrary.defaults=data.default_config;configLibrary.loaded=true;renderPresetLibrary();}
  catch(error){if(error.status!==401&&epoch===store.sessionEpoch&&id===configLibrary.requestId)setText('#preset-feedback',error.message);}
}
function loadConfigDraft(config,label){
  if(!store.config||store.busy||configLibrary.busy)return;
  populateConfig(config);store.configDirty=true;
  setText('#config-feedback',`${label} loaded into the editor. Apply parameters to change the bot.`);
  setText('#preset-feedback',`${label} loaded. The applied configuration is unchanged.`);
}
async function savePreset(replace=false){
  if(store.busy||configLibrary.busy)return;const selected=selectedPreset();if(replace&&!selected)return;
  const name=$('#preset-name').value.trim();if(!name){setText('#preset-feedback','Give this configuration a name first.');$('#preset-name').focus();return;}
  if(!$('#config-form').reportValidity())return;
  const body={name,config:readConfigEditor(),...(replace?{expected_revision:selected.revision}:{})},epoch=store.sessionEpoch;
  configLibrary.requestId++;configLibrary.busy=true;renderPresetLibrary();setText('#preset-feedback',replace?'Updating saved configuration…':'Saving configuration snapshot…');
  try{const data=await api(replace?`/api/config-presets/${encodeURIComponent(selected.id)}`:'/api/config-presets',{method:replace?'PUT':'POST',body:JSON.stringify(body)});if(epoch!==store.sessionEpoch||!store.authenticated)return;const preset=data.preset;configLibrary.presets=configLibrary.presets.filter(item=>item.id!==preset.id);configLibrary.presets.push(preset);configLibrary.selected=preset.id;configLibrary.loaded=true;setText('#preset-feedback',`“${preset.name}” saved. The applied configuration is unchanged.`);toast('Configuration saved to your library.');}
  catch(error){if(error.status!==401&&epoch===store.sessionEpoch){setText('#preset-feedback',error.message);if(error.status===409)await loadPresets(true);}}
  finally{configLibrary.busy=false;renderPresetLibrary();}
}
async function deletePreset(){
  const chosen=selectedPreset();if(!chosen||store.busy||configLibrary.busy)return;
  if(!window.confirm(`Delete saved configuration “${chosen.name}”? The applied bot settings will stay unchanged.`))return;
  const epoch=store.sessionEpoch;configLibrary.requestId++;configLibrary.busy=true;renderPresetLibrary();
  try{await api(`/api/config-presets/${encodeURIComponent(chosen.id)}`,{method:'DELETE',body:JSON.stringify({expected_revision:chosen.revision})});if(epoch!==store.sessionEpoch||!store.authenticated)return;configLibrary.presets=configLibrary.presets.filter(item=>item.id!==chosen.id);configLibrary.selected='';$('#preset-name').value='';setText('#preset-feedback','Saved configuration deleted. The applied configuration is unchanged.');}
  catch(error){if(error.status!==401&&epoch===store.sessionEpoch){setText('#preset-feedback',error.message);if(error.status===409)await loadPresets(true);}}
  finally{configLibrary.busy=false;renderPresetLibrary();}
}
function renderExecutionFlow(state){
  const cfg={...executionDefaults,...state.config},execution=state.execution||{},pending=execution.pending,retry=execution.retry,cancelled=execution.retry_cancelled,position=execution.position||state.position,forming=state.forming_signal||{},now=Date.now()+store.clockOffset;
  const retryOn=cfg.entry_order_mode==='maker'&&cfg.retry_enabled,monitor=cfg.entry_order_mode==='maker'&&cfg.retry_direction_mode==='cancel_on_change',exitMaker=cfg.exit_order_mode==='maker_then_market';
  setText('#flow-entry',cfg.entry_order_mode==='market'?'Market':`Maker · ${policyDuration(cfg.maker_wait_seconds)}`);
  setText('#flow-entry-note',cfg.entry_order_mode==='market'?'Taker execution':'Unfilled entry is skipped');
  setText('#flow-retry',retryOn?`Forming BTC · ${compact(cfg.retry_interval_minutes)} min`:monitor?`BTC checks · ${compact(cfg.retry_interval_minutes)} min`:cfg.entry_order_mode==='market'?'Maker entries only':'Retries disabled');
  setText('#flow-retry-note',retryOn?retryPolicyLabel(cfg.retry_direction_mode):monitor?'Cancel pending entry · retries off':'Next completed 4h decision');
  setText('#flow-exit',exitMaker?`${compact(cfg.hold_minutes/60,2)}h + ${policyDuration(cfg.exit_maker_wait_seconds)} maker`:`${compact(cfg.hold_minutes/60,2)}h · market`);
  setText('#flow-exit-note',`${holdClockLabel(cfg.hold_clock)}${exitMaker?' · market remainder':''}`);
  setText('#decision-policy',monitor?(retryOn?'Forming BTC checks can cancel a pending entry and its retries.':'Pending BTC checks stay active. New retries are off.'):retryOn?'Completed signal first. Forming BTC retries after a missed entry.':'Completed 4h signals. Missed-entry retries are off.');
  let stage='Observing',progress='No order is pending. Enable live trading to act on future signals.';
  if(state.live_enabled){stage=state.entries_paused?'Entries paused':'Waiting for 4h signal';progress=state.entries_paused?'New entries are paused. Owned positions retain their original stop and exit policy.':'Waiting for an eligible completed 4h signal.';}
  if(retry&&retryOn&&!position&&!pending){const interval=Number(cfg.retry_interval_minutes)*60000,last=Math.max(Number(retry.last_decision_time||0),Number(retry.missed_at||0)),next=millis(state.next_retry_at??retry.next_retry_at)??Math.max(Math.ceil(now/interval)*interval,Math.floor(last/interval+1)*interval),end=Number(retry.signal_time)+14400000;stage=state.entries_paused?'Retry paused':'Retry armed';progress=next<end?`Missed entry: next forming BTC check ${timeOnly(next).slice(0,5)} UTC. Checks end at the next 4h decision; no order overlaps another.`:'Retry window ended; waiting for the next completed 4h decision.';}
  if(position){stage='Position managed';progress=`Original planned exit starts ${dateLabel(position.deadline,true)}:${timeOnly(position.deadline).slice(-2)} UTC (${holdClockLabel(position.hold_clock)}). ${position.exit_order_mode==='maker_then_market'?`Maker gets ${policyDuration(position.exit_maker_wait_seconds??900)} before a market remainder.`:'This position uses an immediate market exit.'} ${position.deadline_conservative?'This deadline is conservative and may precede the full holding period; inspect the recorded fill time. ':''}The protective stop remains active.`;}
  if(pending){const exit=pending.kind==='exit',maker=exit?pending.exit_order_mode==='maker':pending.entry_order_mode==='maker';stage=exit?'Exit in progress':'Entry in progress';const expiry=millis(pending.expires_at),left=expiry===null?null:Math.max(0,Math.ceil((expiry-now)/1000));progress=`${exit?'Closing':'Opening'} ETHUSDT · ${maker?'post-only maker':'market'}${pending.proposal?.signal_kind==='forming'?' · forming BTC retry':''}. ${expiry!==null?`${left>0?`${policyDuration(left)} remaining`:'Deadline reached; reconciling'} (${timeOnly(expiry)} UTC). `:''}${pending.cancel_intent?'Cancellation requested; waiting for the exchange outcome.':exit?'Protective stop remains active while the exit reconciles.':'Only this entry is allowed while its outcome is pending.'}`;}
  const cancellationCurrent=cancelled&&Number(cancelled.signal_time)+14400000>now;
  if(cancellationCurrent&&(!position||pending?.kind==='entry')){const next=Number(cancelled.signal_time)+14400000,reason=cancelled.direction==='NEUTRAL'?'Forming BTC became neutral':`Forming BTC changed to ${cancelled.direction||'an opposite signal'}`;stage=pending?.kind==='entry'?'Entry cancellation':'Retry sequence ended';progress=`${reason}. ${pending?.kind==='entry'?'Cancellation requested; waiting for the exchange outcome. ':''}No opposite entry or recovered same-direction retry until the next normal 4h decision at ${timeOnly(next).slice(0,5)} UTC. ${cancelled.reason?String(cancelled.reason).replaceAll('_',' ')+'. ':''}Any filled position retains its protective management.`;}
  if(execution.order_recovery){stage='Verifying order';progress='Matching the original order and its fills to the Bybit account before new entries.';}
  else if(execution.api_outage){stage='API recovery';progress='Temporary entry block: retrying the API and checking positions and orders. Exchange-hosted protective stops remain independent of connectivity. Owner pauses are preserved.';}
  if(execution.halted&&!execution.api_outage?.execution_hold){stage='Review required';progress=execution.last_error||progress;}
  setText('#execution-stage',stage);$('#execution-stage').className=`pill ${execution.halted?'orange':pending?'':'neutral'}`;setText('#execution-progress',progress);
  const show=Boolean(!position&&!cancellationCurrent&&((retryOn&&retry)||((retryOn||monitor)&&pending?.kind==='entry'&&pending.entry_order_mode==='maker')));$('#forming-signal-note').classList.toggle('hidden',!show);
  if(show){const fresh=forming.ready===true&&numeric(forming.observed_at)!==null&&now-Number(forming.observed_at)>=0&&now-Number(forming.observed_at)<=15000;setText('#forming-signal-note',fresh?`Provisional BTC signal: ${forming.direction||'NEUTRAL'} · price $${money(forming.btc_close)} · EMA $${money(forming.ema)} · observed ${timeOnly(forming.observed_at)} UTC. ${cfg.stop_anchor_mode==='eth_1m'?'New attempts anchor the stop to the latest completed ETH 1m close with completed 4h ATR.':'Legacy stop inputs use the completed ETH 4h candle.'} This signal may change before the 4h close.`:forming.ready===true?'Provisional BTC data is not fresh enough for execution (15-second limit). Waiting for a fresh check.':forming.reason||'Waiting for a fresh provisional BTC signal. The completed signal above is a separate 4h decision.');}
}

function normalizedTrade(row) {
  return {id:row.id??row.execId??'',symbol:row.symbol||'ETHUSDT',side:row.side||'—',quantity:row.quantity??row.qty??row.execQty??row.size,price:row.exit_price??row.entry_price??row.execPrice??row.price,pnl:row.pnl??row.closedPnl??null,fees:row.fees??row.execFee??null,time:row.closed_at??row.opened_at??row.execTime??row.createdTime??row.timestamp,status:row.status||'',source:row.source||store.source};
}
function tradeRows(rows,empty='No trades in this history window.') {
  if(!rows.length)return `<tr><td colspan="7" class="table-empty">${escapeHTML(empty)}</td></tr>`;
  return rows.map(raw=>{const row=normalizedTrade(raw),pnl=numeric(row.pnl);return `<tr><td>${escapeHTML(dateLabel(row.time))}</td><td>${escapeHTML(row.symbol)}</td><td>${sidePill(row.side)}</td><td>${compact(row.quantity,6)}</td><td>${money(row.price)}</td><td class="${pnl===null?'':pnl>0?'positive':pnl<0?'negative':''}">${signed(row.pnl)}</td><td><span class="pill neutral">${escapeHTML(row.source)}</span></td></tr>`;}).join('');
}
function renderTrades() {
  const query=$('#trade-search').value.trim().toLowerCase();const rows=store.trades.filter(raw=>{const row=normalizedTrade(raw);return !query||`${row.symbol} ${row.side} ${dateLabel(row.time)} ${row.source}`.toLowerCase().includes(query);});
  $('#all-trades').innerHTML=tradeRows(rows,query?'No trades match your search.':store.source==='strategy'?'The new strategy has no recorded trades yet.':'No exchange trades returned for this history window.');
  setText('#trade-count',`${rows.length} ${rows.length===1?'record':'records'}`);
  $('#recent-trades').innerHTML=tradeRows(store.exchangeTrades.slice(0,7),'No exchange trading history returned yet.');
}
async function loadTrades() {
  const source=store.source;
  try{const data=await api(`/api/trades?source=${encodeURIComponent(source)}`);if(source!==store.source)return;store.trades=Array.isArray(data.trades)?data.trades:[];if(source==='exchange')store.exchangeTrades=store.trades;renderTrades();setText('#trade-history-note',data.note||data.message||(source==='exchange'?'Exchange history, including earlier strategies. Availability is bounded by the exchange API.':'Trades recorded by this strategy. Earlier bots are not included.'));}
  catch(error){if(error.status!==401){$('#all-trades').innerHTML=tradeRows([],error.message);setText('#trade-history-note','History could not be refreshed.');}}
}
async function loadRecentTrades() {
  try{const data=await api('/api/trades?source=exchange');store.exchangeTrades=Array.isArray(data.trades)?data.trades:[];if(store.source==='exchange')store.trades=store.exchangeTrades;renderTrades();}catch(error){if(error.status!==401)$('#recent-trades').innerHTML=tradeRows([],`Exchange history unavailable: ${error.message}`);}
}
function renderEvents(events) {
  if(!events?.length){$('#events-list').innerHTML='<div class="empty-inline">No recorded events yet. Configuration and execution changes will appear here.</div>';return;}
  $('#events-list').innerHTML=events.slice(0,50).map(event=>`<div class="event"><span class="event-icon">${icon(String(event.type||'').includes('config')?'sliders':String(event.level).toLowerCase()==='error'?'info':'activity')}</span><div><strong>${escapeHTML(String(event.type||event.level||'Activity').replaceAll('_',' '))}</strong><p>${escapeHTML(event.message||'')}</p></div><time datetime="${escapeHTML(millis(event.timestamp)!==null?new Date(millis(event.timestamp)).toISOString():'')}">${escapeHTML(dateLabel(event.timestamp,true))} UTC</time></div>`).join('');
}
async function loadEvents(){try{const data=await api('/api/events');store.events=data.events||[];renderEvents(store.events);}catch(error){if(error.status!==401&&!store.events.length)$('#events-list').innerHTML=`<div class="empty-inline">${escapeHTML(error.message)}</div>`;}}
function exportTrades(){if(!store.trades.length){toast('There are no trades to export.',true);return;}const fields=['time_utc','symbol','side','quantity','price','pnl','fees','source','id'];const safe=v=>{let s=String(v??'');if(/^[\s]*[=+\-@]/.test(s))s=`'${s}`;return `"${s.replaceAll('"','""')}"`;};const rows=store.trades.map(raw=>{const t=normalizedTrade(raw);return [millis(t.time)!==null?new Date(millis(t.time)).toISOString():'',t.symbol,t.side,t.quantity,t.price,t.pnl,t.fees,t.source,t.id].map(safe).join(',');});const url=URL.createObjectURL(new Blob(['\uFEFF'+fields.join(',')+'\n'+rows.join('\n')],{type:'text/csv;charset=utf-8'}));const a=document.createElement('a');a.href=url;a.download=`trenddesk-${store.source}-${new Date().toISOString().slice(0,10)}.csv`;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}

function renderLiveSummary() {
  const state=store.state||{},account=state.account||{},currentConfig=state.config||store.config||{},config=store.activationConfig||currentConfig,r=state.readiness||{},proposal=r.proposal||{};
  const currentVersion=numeric(currentConfig.version);
  if(store.activationVersion!==null&&currentVersion!==store.activationVersion)store.activationChanged=true;
  const unresolved=Boolean(state.execution?.pending||state.execution?.protection_pending||state.execution?.position||state.position);
  const maker=config.entry_order_mode!=='market';
  const rows=[['Reviewed configuration',store.activationVersion===null?'Unavailable':`v${store.activationVersion}`],['Account equity',`${money(account.equity)} USDT`],['Instrument','ETHUSDT linear perpetual'],['Planned stop risk',`${percent(config.risk_fraction,1)} · ≈ ${money(numeric(account.equity)!==null?Number(account.equity)*Number(config.risk_fraction||0):null)} USDT`],['Entry notional / equity cap',`${compact(config.notional_cap,2)}×`],['Margin mode',humanMargin(account.margin_mode)],['Entry execution',maker?'Post-only maker':'Market'],['Maker entry wait',maker?`${policyDuration(config.maker_wait_seconds??3600)} · no market fallback`:'Not applicable'],['Missed-entry retries',!maker?'Not applicable · market entries':config.retry_enabled===false?'Disabled':`Forming BTC every ${compact(config.retry_interval_minutes??15)} min · ${retryPolicyLabel(config.retry_direction_mode)}`],['Pending maker checks',maker&&config.retry_direction_mode==='cancel_on_change'?`Every ${compact(config.retry_interval_minutes??15)} min · cancel if neutral / opposite, even with retries off`:'Not configured'],['Stop anchor',stopAnchorLabel(config.stop_anchor_mode)],['Holding clock',holdClockLabel(config.hold_clock)],['Planned exit starts',`${compact(Number(config.hold_minutes??4320)/60,2)}h after first fill${config.hold_clock==='entry_minute'?' rounded down to the minute':''}`],['Planned exit execution',config.exit_order_mode==='market'?'Immediate market':`Maker ${policyDuration(config.exit_maker_wait_seconds??900)}, then market remainder`],['Protective stop','Immediate market'],['Actual maker fee',percent(account.maker_fee,3)],['Actual taker fee',percent(account.taker_fee,3)]];
  if(!store.activationChanged&&numeric(proposal.quantity)!==null){rows.push(['Current proposed quantity',`${compact(proposal.quantity,6)} ETH`]);rows.push(['Current estimated entry',`${money(proposal.estimated_entry??proposal.entry)} USDT`]);rows.push(['Current proposed stop',`${money(proposal.stop)} USDT`]);rows.push(['Current proposed notional',`${money(proposal.notional)} USDT`]);rows.push(['Planned price risk',`${money(proposal.planned_price_risk??proposal.planned_risk)} USDT`]);rows.push(['Estimated initial margin',`${money(proposal.initial_margin_estimate??proposal.margin_required)} USDT`]);if(numeric(proposal.exchange_leverage)!==null)rows.push(['Exchange leverage',`${compact(proposal.exchange_leverage)}×`]);}
  $('#live-summary').innerHTML=rows.map(([label,value])=>`<div class="rule-row"><span>${escapeHTML(label)}</span><strong>${escapeHTML(value)}</strong></div>`).join('');
  const ready=r.ready===true&&store.activationVerified&&!store.activationChanged&&!store.activationError&&Number.isInteger(store.activationVersion)&&!unresolved;
  $('#live-readiness').innerHTML=store.activationChanged?`<strong>Configuration changed after this review.</strong><p>You reviewed v${escapeHTML(store.activationVersion)}; the current configuration is v${escapeHTML(currentVersion)}. Close and reopen this confirmation to review the new settings.</p>`:store.activationError?escapeHTML(store.activationError):unresolved?'A managed position or pending execution must be flat and reconciled before reactivation.':!store.activationVerified?'Refreshing account and readiness checks…':ready?`<div class="ready-note">${icon('check')}Ready to enable.</div>${r.entry_reasons?.length?`<p>Current entry exclusions:</p><ul>${r.entry_reasons.map(reason=>`<li>${escapeHTML(reason)}</li>`).join('')}</ul>`:''}`:`<strong>Live activation is currently blocked.</strong><ul>${(r.reasons?.length?r.reasons:['Readiness has not been confirmed.']).map(reason=>`<li>${escapeHTML(reason)}</li>`).join('')}</ul>`;
  $('#confirm-live').disabled=!ready||$('#live-confirmation').value!=='ENABLE LIVE TRADING'||store.busy||Boolean(state.execution?.api_outage||state.execution?.order_recovery)||(state.live_enabled===true&&!state.execution?.halted);
}
async function openLiveDialog() {
  if(!store.authenticated||store.busy)return;
  const config=store.state?.config||store.config||{};
  store.activationConfig=JSON.parse(JSON.stringify(config));store.activationVersion=numeric(config.version);store.activationChanged=false;store.activationError='';store.activationVerified=false;
  $('#live-confirmation').value='';renderLiveSummary();$('#live-dialog').showModal();
  try{const state=await api('/api/state');store.activationVerified=true;renderState(state);renderLiveSummary();}
  catch(error){store.activationVerified=false;store.activationError=error.status===401?'Sign in again before enabling trading.':'Fresh readiness checks failed. Close this dialog and try again.';renderLiveSummary();}
}
async function control(action,confirmation) {
  if(store.busy)return;
  if(action==='enable_live'){renderLiveSummary();if($('#confirm-live').disabled||confirmation!=='ENABLE LIVE TRADING'){toast('Review the current configuration and readiness before enabling live trading.',true);return;}}
  const body={action,...(confirmation?{confirmation}:{}),...(action==='enable_live'?{expected_version:store.activationVersion}:{})};
  store.busy=true;renderLiveSummary();
  try{const data=await api('/api/control',{method:'POST',body:JSON.stringify(body)});if(action==='enable_live')$('#live-dialog').close();toast(data.message||({enable_live:'Live trading enabled. The strategy will wait for an eligible decision.',disable_live:'Live entries disabled. Existing position protection remains in place.',pause:'New entries paused. Position protection remains active.',resume:'New entries resumed.'}[action]||'Control updated.'));await refreshState();await loadEvents();}
  catch(error){if(action==='enable_live'){store.activationVerified=false;store.activationError=`${error.message} Close and reopen this confirmation before trying again.`;}if(error.status!==401)toast(error.message,true);}
  finally{store.busy=false;if(store.state)renderState(store.state);}
}
async function loadResearch(){try{store.research=await api('/api/research');renderResearch();}catch(error){if(error.status!==401)$('#research-status').innerHTML=`<div class="empty-inline">${escapeHTML(error.message)}</div>`;}}
function researchLine(label,value,tone=''){return `<div class="research-line"><span>${escapeHTML(label)}</span><strong class="${tone}">${escapeHTML(value??'—')}</strong></div>`;}
function renderResearch(){
  const data=store.research;
  if(data){
    const reportLabels={benchmarks_reproduced:'PDF benchmarks reproduced to reported rounding',complete_with_differences:'Completed with differences — investigate',reproduction_pending:'Reproduction pending',running:'Reconstruction in progress',blocked:'Reconstruction blocked',downloaded_not_backtested:'Data downloaded; backtest pending'};
    const profileLabels={matches_reported_rounding:'Matches PDF rounding',mismatch_requires_investigation:'Mismatch — investigation required',separate_direct_sizing_model:'Separate direct-sizing model',separate_frozen_baseline_quantity_counterfactual:'Frozen baseline quantities — counterfactual',different_evaluation_period:'Different evaluation period',verified:'Verified result',complete:'Computed result'};
    const computedStatuses=new Set(Object.keys(profileLabels));
    let html=researchLine('Reproduction status',reportLabels[data.status]||String(data.status||'Not completed').replaceAll('_',' '),data.status==='complete_with_differences'||data.status==='blocked'?'orange-text':data.status==='benchmarks_reproduced'?'positive':'');
    if(data.evaluation)html+=researchLine('Actual evaluation period',`${dateLabel(data.evaluation.start_ms,true)} — ${dateLabel(data.evaluation.end_ms,true)} UTC`);
    for(const profile of data.profiles||[]){
      const status=profile.status||'Not verified',tone=status==='matches_reported_rounding'?'positive':['mismatch_requires_investigation','different_evaluation_period'].includes(status)?'orange-text':'';
      html+='<div class="research-profile">'+researchLine(profile.name||'Profile',profileLabels[status]||String(status).replaceAll('_',' '),tone);
      if(computedStatuses.has(status)){
        html+=researchLine('Computed return / maximum drawdown',`${money(profile.return_pct)}% / ${money(profile.max_drawdown_pct)}%`);
        html+=researchLine('Computed closed trades',compact(profile.trades,0));
        const comparison=profile.pdf_comparison||{};
        if(comparison.expected){html+=researchLine('PDF return / drawdown',`${money(comparison.expected.return_pct)}% / ${money(comparison.expected.max_drawdown_pct)}%`);html+=researchLine('PDF closed trades',compact(comparison.expected.trades,0));}
        if(comparison.differences){html+=researchLine('Return / drawdown difference',`${signed(comparison.differences.return_pct,4)} pp / ${signed(comparison.differences.max_drawdown_pct,4)} pp`,tone);html+=researchLine('Trade-count difference',signed(comparison.differences.trades,0),tone);}
        if(Object.hasOwn(profile,'terminal_position'))html+=researchLine('Terminal position',profile.terminal_position?'Open, marked to final price':'Flat');
        if(profile.reference_path_comparison)html+=researchLine('Reference trade-path comparison',profile.reference_path_comparison.path_matches_reference?'Matches reference path':`${compact(profile.reference_path_comparison.mismatch_count,0)} mismatches`,profile.reference_path_comparison.path_matches_reference?'':'orange-text');
      }
      if(profile.source)html+=`<p class="research-description research-source">${escapeHTML(profile.source)}</p>`;
      html+='</div>';
    }
    if(data.downloads){const d=data.downloads;html+=researchLine('Historical data',typeof d==='string'?d:d.status||'Pending');if(d.candles!==undefined)html+=researchLine('Candles loaded',compact(d.candles,0));}
    for(const note of data.notes||[])html+=`<p class="research-description">${escapeHTML(note)}</p>`;
    $('#research-status').innerHTML=html;
  }
  const state=store.state;if(!state)return;const a=state.account||{},r=state.readiness||{};
  let html=researchLine('Account connection',a.connected?'Connected':'Unavailable',a.connected?'positive':'orange-text')+researchLine('Margin mode',humanMargin(a.margin_mode))+researchLine('Exchange leverage',numeric(a.leverage)!==null?`${compact(a.leverage,2)}×`:'Not reported')+researchLine('Account maker fee',percent(a.maker_fee,3))+researchLine('Account taker fee',percent(a.taker_fee,3))+researchLine('Current entry policy',state.config?.entry_order_mode==='market'?'Market':'Post-only maker')+researchLine('PDF taker-fee assumption','0.055%')+researchLine('Activation readiness',r.ready===true?'Ready to enable':'Blocked',r.ready===true?'positive':'orange-text')+researchLine('Current proposed entry',r.entry_ready===true?'Feasible':'Excluded',r.entry_ready===true?'positive':'orange-text');
  if(r.reasons?.length)html+=`<p class="research-description">${r.reasons.map(escapeHTML).join('<br>')}</p>`;if(r.entry_reasons?.length)html+=`<p class="research-description">Current entry exclusions: ${r.entry_reasons.map(escapeHTML).join(' · ')}</p>`;$('#research-feasibility').innerHTML=html;
}

/* Observed account balances: no inferred wallet history or cashflow adjustment. */
function durationLabel(seconds){const value=numeric(seconds);if(value===null)return '—';if(value<60)return `${Math.round(value)}s`;if(value<3600)return `${Math.round(value/60)}m`;if(value<86400)return `${Math.floor(value/3600)}h ${Math.floor(value%3600/60)}m`;return `${Math.floor(value/86400)}d ${Math.floor(value%86400/3600)}h`;}
function performancePercent(value,digits=2){return numeric(value)===null?'—':`${money(value,digits)}%`;}
function renderPerformanceStatus(){
  const view=accountPerformance,data=view.data,coverage=data?.coverage||{},status=$('#performance-status');
  const age=numeric(coverage.age_seconds)===null?null:Number(coverage.age_seconds)+Math.max(0,(Date.now()-view.receivedAt)/1000);
  const stale=Boolean(view.error||(data?.status!=='empty'&&(coverage.stale||(age!==null&&age>180))));
  $('#account-performance').classList.toggle('is-stale',stale);
  let label=view.loading?(data?'Refreshing':'Loading observations'):view.error?'Update unavailable':!data?'Waiting for observations':data.status==='empty'?'No observations':stale?'History stale':data.status==='single_sample'?'1 observation':'Observed balances';
  status.textContent=label;status.className=`pill ${stale?'orange':'neutral'}`;
  if(view.error)setText('#performance-freshness',`${view.error}${data?' · Previous snapshot retained':''}`);
  else if(data&&numeric(coverage.age_seconds)!==null){const elapsed=Math.max(0,(Date.now()-view.receivedAt)/1000);setText('#performance-freshness',`Latest observation ${durationLabel(Number(coverage.age_seconds)+elapsed)} ago`);}
  else setText('#performance-freshness',view.loading?'Fetching account history…':'No latest observation');
  $('#performance-export').setAttribute('aria-disabled',String(!store.authenticated||!data||view.loading));
}
function clearPerformanceValues(){
  ['equity','wallet','change','max-dd','start','peak','current-dd','unrealised'].forEach(name=>{setText(`#performance-${name}`,'—');setTone($(`#performance-${name}`),null);});
  setText('#performance-wallet-note','Actual reported balance');setText('#performance-change-note','Not trading profit');setText('#performance-max-dd-note','Selected period · observed minutes');setText('#performance-start-note','First actual observation');setText('#performance-current-dd-note','Latest observation vs. period peak');
  setText('#performance-observed','No observations loaded');setText('#performance-coverage-summary','Coverage is measured between the first and last actual observations.');
  setText('#performance-sampling-note','Missing observations and unknown wallet balances are left as gaps.');setText('#performance-gap-note','');setText('#performance-absolute-dd-note','');
  $('#performance-wallet-gap').classList.add('hidden');
}
function resetPerformance(){
  accountPerformance.requestId++;accountPerformance.data=null;accountPerformance.loading=false;accountPerformance.error='';accountPerformance.receivedAt=0;
  clearPerformanceValues();performanceChart.setData(null);$('#performance-empty').classList.remove('hidden');$('#performance-empty').innerHTML='<p>Sign in to view account observations.</p>';renderPerformanceStatus();
}
function renderPerformance(data){
  const summary=data.summary||{},coverage=data.coverage||{},downsample=data.downsampling||{};
  setText('#performance-equity',money(summary.ending_equity));setText('#performance-wallet',money(summary.latest_wallet_balance));
  setText('#performance-change',signed(summary.change_usdt));setTone($('#performance-change'),summary.change_usdt);
  setText('#performance-max-dd',performancePercent(summary.max_drawdown_pct));
  setText('#performance-start',money(summary.starting_equity));setText('#performance-peak',money(summary.peak_equity));
  setText('#performance-current-dd',performancePercent(summary.current_drawdown_pct));
  setText('#performance-unrealised',signed(summary.latest_unrealised_pnl));setTone($('#performance-unrealised'),summary.latest_unrealised_pnl);
  setText('#performance-wallet-note',numeric(summary.latest_wallet_balance)===null?'Not recorded at latest observation':'USDT · actual wallet field');
  setText('#performance-change-note',numeric(summary.change_pct)===null?'Percent unavailable · not trading profit':`${signed(summary.change_pct)}% · not trading profit`);
  setText('#performance-max-dd-note',numeric(summary.max_drawdown_amount_at_max_pct)===null?'Needs an observed positive peak':`${money(summary.max_drawdown_amount_at_max_pct)} USDT · same event`);
  setText('#performance-current-dd-note',numeric(summary.current_drawdown_usdt)===null?'Needs an observed positive peak':`${money(summary.current_drawdown_usdt)} USDT below period peak`);
  setText('#performance-start-note',coverage.observed_from?`${dateLabel(coverage.observed_from,true)} UTC`:'No observation in this period');
  $('#performance-max-dd-stat').title=`Largest percentage drawdown within selected observed minutes. ${coverage.observed_from?'Peaks restart at the first selected observation. ':''}${summary.max_drawdown_pct_peak_time&&summary.max_drawdown_pct_trough_time?`Peak ${dateLabel(summary.max_drawdown_pct_peak_time)} UTC; trough ${dateLabel(summary.max_drawdown_pct_trough_time)} UTC. `:''}The displayed USDT amount belongs to this same percentage-drawdown event.`;
  setText('#performance-observed',coverage.observed_from&&coverage.observed_to?`${dateLabel(coverage.observed_from)} → ${dateLabel(coverage.observed_to)} UTC`:'No observations in the selected period');
  const count=numeric(coverage.valid_samples),missing=numeric(coverage.missing_samples),gapCount=numeric(coverage.gap_count);
  setText('#performance-coverage-summary',count===null?'Observation coverage unavailable':`${compact(count,0)} observed minute${count===1?'':'s'} · ${performancePercent(coverage.coverage_pct,1)} coverage within this span${gapCount!==null?` · ${compact(gapCount,0)} gap${gapCount===1?'':'s'}`:''}${missing!==null?` / ${compact(missing,0)} missing minute${missing===1?'':'s'}`:''}`);
  const walletCount=numeric(coverage.wallet_samples),unknownWallet=count!==null&&walletCount!==null?Math.max(0,count-walletCount):null;
  $('#performance-wallet-gap').classList.toggle('hidden',!unknownWallet);
  if(unknownWallet)setText('#performance-wallet-gap',walletCount===0?'Wallet balance was not recorded in these observations. Its history remains unavailable; no values are inferred from equity.':`Wallet balance is unavailable for ${compact(unknownWallet,0)} observed minute${unknownWallet===1?'':'s'}. Its line starts only where actual wallet values exist, with unknown intervals left as gaps.`);
  setText('#performance-sampling-note',downsample.applied?`The chart shows ${compact(downsample.output_points,0)} selected points from ${compact(downsample.input_points,0)} valid observations. Summary metrics use the full selected history, including its drawdown extremes. CSV exports all selected raw samples.`:`The chart shows all ${compact(count,0)} valid retained observations. CSV exports all selected raw samples. No balances are invented at the requested period boundary.`);
  setText('#performance-gap-note',`${numeric(coverage.invalid_samples)!==null?`${compact(coverage.invalid_samples,0)} invalid sample${coverage.invalid_samples===1?' was':'s were'} excluded. `:''}${gapCount?`Largest missing interval: ${durationLabel(coverage.max_gap_seconds)}. Missing-minute spans break both balance lines; wallet-only gaps break the wallet line. `:'There are no reported internal missing-minute gaps. '}${coverage.gaps_truncated?'The detailed gap list is shortened; chart break markers still identify discontinuities.':''}`);
  setText('#performance-absolute-dd-note',numeric(summary.max_drawdown_usdt)!==null?`The largest absolute drawdown was ${money(summary.max_drawdown_usdt)} USDT. It may be a different event from the largest percentage drawdown.`:'');
  performanceChart.setData(data);
  const empty=$('#performance-empty');empty.classList.toggle('hidden',Boolean(data.series?.length));
  if(!data.series?.length)empty.innerHTML='<p>No account observations in this period.<br>Balances will appear as actual snapshots are collected.</p>';
  renderPerformanceStatus();
}
async function loadPerformance(force=false){
  if(!store.authenticated||store.explicitLogout||document.hidden||store.page!=='overview')return;
  if(accountPerformance.loading&&!force)return;
  const requestId=++accountPerformance.requestId,epoch=store.sessionEpoch,range=accountPerformance.range;
  accountPerformance.loading=true;accountPerformance.error='';renderPerformanceStatus();
  if(!accountPerformance.data){$('#performance-empty').classList.remove('hidden');$('#performance-empty').innerHTML='<span class="loading-ring"></span><p>Loading account observations</p>';}
  try{
    const data=await api(`/api/performance?range=${encodeURIComponent(range)}`);
    if(requestId!==accountPerformance.requestId||epoch!==store.sessionEpoch||range!==accountPerformance.range||!store.authenticated)return;
    if(data.range!==range||data.currency!=='USDT'||data.scope!=='unadjusted_account_equity'||!Array.isArray(data.series))throw new Error('Unexpected account-history response');
    accountPerformance.data=data;accountPerformance.receivedAt=Date.now();accountPerformance.error='';accountPerformance.loading=false;renderPerformance(data);
  }catch(error){
    if(requestId!==accountPerformance.requestId||epoch!==store.sessionEpoch||!store.authenticated)return;
    accountPerformance.loading=false;accountPerformance.error=error.status===401?'Sign in again':'Account history could not be refreshed';
    if(!accountPerformance.data){clearPerformanceValues();$('#performance-empty').classList.remove('hidden');$('#performance-empty').innerHTML=`<p>${escapeHTML(error.message||'Account history is temporarily unavailable.')}<br>Use the workspace refresh button to retry.</p>`;}
    renderPerformanceStatus();
  }finally{if(requestId===accountPerformance.requestId&&epoch===store.sessionEpoch){accountPerformance.loading=false;renderPerformanceStatus();}}
}
function selectPerformanceRange(range){
  if(!['24h','7d','30d','all'].includes(range)||range===accountPerformance.range)return;
  accountPerformance.range=range;accountPerformance.requestId++;accountPerformance.data=null;accountPerformance.error='';accountPerformance.loading=false;
  $$('[data-performance-range]').forEach(button=>{const active=button.dataset.performanceRange===range;button.classList.toggle('active',active);button.setAttribute('aria-pressed',String(active));});
  $('#performance-export').href=`/api/performance.csv?range=${encodeURIComponent(range)}`;
  clearPerformanceValues();performanceChart.setData(null);loadPerformance(true);
}
async function exportPerformance(event){
  event.preventDefault();if($('#performance-export').getAttribute('aria-disabled')==='true'||!store.authenticated)return;
  const epoch=store.sessionEpoch,range=accountPerformance.range,controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),30000);
  try{
    const response=await fetch(`/api/performance.csv?range=${encodeURIComponent(range)}`,{credentials:'same-origin',cache:'no-store',signal:controller.signal});
    if(epoch!==store.sessionEpoch||!store.authenticated)return;
    if(response.status===401){showLogin();throw new Error('Sign in again to download account history.');}
    if(!response.ok||!(response.headers.get('content-type')||'').includes('text/csv'))throw new Error('The account-history CSV is temporarily unavailable.');
    const blob=await response.blob();if(epoch!==store.sessionEpoch||!store.authenticated)return;
    const url=URL.createObjectURL(blob),link=document.createElement('a');link.href=url;link.download=`trenddesk-account-${range}-${new Date().toISOString().slice(0,10)}.csv`;link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
  }catch(error){if(epoch===store.sessionEpoch)toast(error.name==='AbortError'?'CSV export timed out. Please retry.':error.message,true);}
  finally{clearTimeout(timeout);}
}
class AccountPerformanceChart {
  constructor(canvas){
    this.canvas=canvas;this.context=canvas.getContext('2d');this.points=[];this.data=null;this.selected=-1;this.inspecting=false;this.pointerActive=false;this.plot=null;
    this.resizeObserver=new ResizeObserver(()=>this.draw());this.resizeObserver.observe(canvas.parentElement);
    const select=event=>{if(!this.points.length||!this.plot)return;const x=event.clientX-canvas.getBoundingClientRect().left;const target=this.plot.first+(Math.max(0,Math.min(this.plot.width,x-this.plot.left))/this.plot.width)*(this.plot.last-this.plot.first);let low=0,high=this.points.length-1;while(low<high){const mid=Math.floor((low+high)/2);if(this.points[mid].time<target)low=mid+1;else high=mid;}let index=low;if(index>0&&Math.abs(this.points[index-1].time-target)<Math.abs(this.points[index].time-target))index--;this.selected=index;this.inspecting=true;this.draw();this.inspect();};
    canvas.addEventListener('pointermove',event=>{if(event.pointerType!=='touch'||this.pointerActive)select(event);});
    canvas.addEventListener('pointerdown',event=>{this.pointerActive=true;select(event);if(event.pointerType==='touch')canvas.setPointerCapture(event.pointerId);});
    canvas.addEventListener('pointerup',event=>{this.pointerActive=false;if(canvas.hasPointerCapture(event.pointerId))canvas.releasePointerCapture(event.pointerId);});
    canvas.addEventListener('pointercancel',()=>{this.pointerActive=false;});
    canvas.addEventListener('pointerleave',event=>{if(event.pointerType!=='touch'&&!this.pointerActive){this.inspecting=false;this.selected=this.points.length-1;this.inspect();this.draw();}});
    canvas.addEventListener('keydown',event=>{if(!this.points.length||!['ArrowLeft','ArrowRight','Home','End','Escape'].includes(event.key))return;event.preventDefault();if(event.key==='Escape'){this.inspecting=false;this.selected=this.points.length-1;}else{this.inspecting=true;const current=this.selected<0?this.points.length-1:this.selected;this.selected=event.key==='Home'?0:event.key==='End'?this.points.length-1:Math.max(0,Math.min(this.points.length-1,current+(event.key==='ArrowLeft'?-1:1)));}this.inspect();this.draw();});
  }
  setData(data){
    const previous=this.inspecting?this.points[this.selected]?.time:null;this.data=data;
    this.points=(data?.series||[]).map(point=>({time:numeric(point.time),equity:numeric(point.equity),wallet:numeric(point.wallet_balance),unrealised:numeric(point.unrealised_pnl),drawdown:numeric(point.drawdown_pct),gap:point.gap_before===true,walletGap:point.wallet_gap_before===true})).filter(point=>point.time!==null&&point.equity!==null).sort((a,b)=>a.time-b.time);
    const same=previous===null?-1:this.points.findIndex(point=>point.time===previous);this.selected=same>=0?same:this.points.length-1;if(!data)this.inspecting=false;this.inspect();this.draw();
  }
  inspect(){
    const point=this.points[this.selected];
    if(!point){setText('#performance-inspect-time','No observed minute selected');setText('#performance-inspect-equity','—');setText('#performance-inspect-wallet','—');setText('#performance-inspect-dd','—');this.canvas.setAttribute('aria-label','Observed USDT equity, wallet balance, and drawdown. No observations loaded.');return;}
    const label=`${dateLabel(point.time)} UTC${this.inspecting?'':' · latest plotted point'}`;
    setText('#performance-inspect-time',label);setText('#performance-inspect-equity',money(point.equity));setText('#performance-inspect-wallet',money(point.wallet));setText('#performance-inspect-dd',performancePercent(point.drawdown));
    this.canvas.setAttribute('aria-label',`${label}. Equity ${money(point.equity)} USDT. Wallet ${point.wallet===null?'not recorded':money(point.wallet)+' USDT'}. Drawdown ${performancePercent(point.drawdown)}. Use arrow keys to inspect observations.`);
  }
  draw(){
    const canvas=this.canvas,rect=canvas.getBoundingClientRect(),w=rect.width,h=rect.height;if(!w||!h)return;const dpr=Math.min(2,window.devicePixelRatio||1);if(canvas.width!==Math.round(w*dpr)||canvas.height!==Math.round(h*dpr)){canvas.width=Math.round(w*dpr);canvas.height=Math.round(h*dpr);}const ctx=this.context;ctx.setTransform(dpr,0,0,dpr,0,0);ctx.clearRect(0,0,w,h);if(!this.points.length){this.plot=null;return;}
    const left=12,right=w<430?62:77,top=17,bottom=28,pw=w-left-right,mainHeight=Math.floor((h-top-bottom-38)*.69),ddTop=top+mainHeight+35,ddHeight=h-bottom-ddTop;
    const first=this.points[0].time,last=this.points.at(-1).time,single=first===last,px=time=>single?left+pw/2:left+(time-first)/(last-first)*pw;
    this.plot={left,width:pw,first,last};
    const values=[];for(const point of this.points){if(accountPerformance.equityVisible)values.push(point.equity);if(accountPerformance.walletVisible&&point.wallet!==null)values.push(point.wallet);}
    const haveValues=values.length>0;let min=haveValues?Math.min(...values):0,max=haveValues?Math.max(...values):1;const spread=max-min,padding=spread>0?spread*.16:Math.max(Math.abs(max)*.003,.01);min-=padding;max+=padding;const py=value=>top+(max-value)/(max-min)*mainHeight;
    const drawdowns=this.points.map(point=>point.drawdown).filter(value=>value!==null),maxDrawdown=Math.max(0,...drawdowns),ddScale=maxDrawdown>0?maxDrawdown*1.2:1,dy=value=>ddTop+(value/ddScale)*ddHeight;
    ctx.font='9px ui-monospace, monospace';ctx.textBaseline='middle';ctx.textAlign='left';ctx.lineWidth=.6;ctx.strokeStyle='#303a2c';ctx.fillStyle='#7e8e74';
    for(let i=0;i<4;i++){const y=top+mainHeight*i/3;ctx.beginPath();ctx.moveTo(left,y);ctx.lineTo(w-right,y);ctx.stroke();if(haveValues)ctx.fillText(money(max-(max-min)*i/3,2),w-right+8,y);}
    ctx.fillStyle='#83947a';ctx.font='8px -apple-system, BlinkMacSystemFont, sans-serif';ctx.fillText('USDT',w-right+8,Math.max(6,top-11));ctx.fillText('DRAWDOWN · OBSERVED MINUTES',left,ddTop-14);
    for(const fraction of [0,.5,1]){const y=ddTop+ddHeight*fraction;ctx.strokeStyle=fraction===0?'#45523b':'#293124';ctx.beginPath();ctx.moveTo(left,y);ctx.lineTo(w-right,y);ctx.stroke();ctx.font='8px ui-monospace, monospace';ctx.fillStyle='#98896e';ctx.fillText(fraction===0?'0%':`−${money(ddScale*fraction,2)}%`,w-right+8,y);}
    const labels=single?1:w<430?3:5;ctx.font='8px ui-monospace, monospace';ctx.fillStyle='#73806b';
    for(let i=0;i<labels;i++){const time=single?first:first+(last-first)*i/(labels-1),x=px(time),date=new Date(time*1000);const label=last-first<=86400?date.toISOString().slice(11,16):`${String(date.getUTCDate()).padStart(2,'0')} ${date.toLocaleString('en-GB',{month:'short',timeZone:'UTC'})}`;ctx.textAlign=i===0&&!single?'left':i===labels-1&&!single?'right':'center';ctx.fillText(label,x,h-11);if(i>0&&i<labels-1){ctx.strokeStyle='#263021';ctx.beginPath();ctx.moveTo(x,top);ctx.lineTo(x,top+mainHeight);ctx.moveTo(x,ddTop);ctx.lineTo(x,ddTop+ddHeight);ctx.stroke();}}
    ctx.textAlign='left';
    ctx.save();ctx.beginPath();ctx.rect(left,top,pw,mainHeight);ctx.rect(left,ddTop,pw,ddHeight);ctx.clip();
    for(const gap of this.data?.coverage?.gaps||[]){const from=numeric(gap.from),to=numeric(gap.to);if(from===null||to===null||to<first||from>last)continue;const x=px(Math.max(first,from)),end=px(Math.min(last,to+60));ctx.fillStyle='#b0925520';ctx.fillRect(x,top,Math.max(2,end-x),mainHeight);ctx.fillRect(x,ddTop,Math.max(2,end-x),ddHeight);}
    const paint=(field,color,y,base,fill,wallet=false)=>{
      let segment=[];const flush=()=>{if(!segment.length)return;if(fill&&segment.length>1){ctx.beginPath();ctx.moveTo(px(segment[0].time),base);for(const point of segment)ctx.lineTo(px(point.time),y(point[field]));ctx.lineTo(px(segment.at(-1).time),base);ctx.closePath();const gradient=ctx.createLinearGradient(0,field==='drawdown'?ddTop:top,0,field==='drawdown'?ddTop+ddHeight:base);gradient.addColorStop(0,field==='drawdown'?'#d3a36912':'#bfe99224');gradient.addColorStop(1,field==='drawdown'?'#d3a3693b':'#bfe99203');ctx.fillStyle=gradient;ctx.fill();}ctx.beginPath();ctx.strokeStyle=color;ctx.lineWidth=field==='drawdown'?1.3:1.7;ctx.setLineDash(wallet?[5,3]:[]);segment.forEach((point,index)=>{if(index)ctx.lineTo(px(point.time),y(point[field]));else ctx.moveTo(px(point.time),y(point[field]));});ctx.stroke();ctx.setLineDash([]);if(segment.length===1){ctx.beginPath();ctx.fillStyle=color;ctx.arc(px(segment[0].time),y(segment[0][field]),3,0,Math.PI*2);ctx.fill();}segment=[];};
      for(const point of this.points){if(point[field]===null){flush();continue;}if(point.gap||(wallet&&point.walletGap))flush();segment.push(point);}flush();
    };
    if(accountPerformance.equityVisible)paint('equity','#c2ef84',py,top+mainHeight,true);
    if(accountPerformance.walletVisible)paint('wallet','#b5a4df',py,top+mainHeight,false,true);
    paint('drawdown','#d6ad78',dy,ddTop,true);
    if(this.inspecting&&this.selected>=0){const point=this.points[this.selected],x=px(point.time);ctx.setLineDash([3,3]);ctx.strokeStyle='#a4b195';ctx.lineWidth=.8;ctx.beginPath();ctx.moveTo(x,top);ctx.lineTo(x,ddTop+ddHeight);ctx.stroke();ctx.setLineDash([]);for(const [value,y,color,visible] of [[point.equity,py,'#c2ef84',accountPerformance.equityVisible],[point.wallet,py,'#b5a4df',accountPerformance.walletVisible],[point.drawdown,dy,'#d6ad78',true]]){if(value!==null&&visible){ctx.beginPath();ctx.fillStyle='#172015';ctx.strokeStyle=color;ctx.lineWidth=1.5;ctx.arc(x,y(value),3,0,Math.PI*2);ctx.fill();ctx.stroke();}}}
    ctx.restore();
    if(!haveValues){ctx.fillStyle='#8c988c';ctx.font='10px -apple-system, BlinkMacSystemFont, sans-serif';ctx.textAlign='center';ctx.fillText(accountPerformance.walletVisible?'No recorded wallet balance in this period.':'Turn on a balance line to view it.',left+pw/2,top+mainHeight/2);ctx.textAlign='left';}
    if(!drawdowns.length){ctx.fillStyle='#8c988c';ctx.font='9px -apple-system, BlinkMacSystemFont, sans-serif';ctx.textAlign='center';ctx.fillText('Drawdown is unavailable until a positive equity peak exists.',left+pw/2,ddTop+ddHeight/2);ctx.textAlign='left';}
    else if(maxDrawdown===0){ctx.fillStyle='#6f7e66';ctx.font='9px -apple-system, BlinkMacSystemFont, sans-serif';ctx.textAlign='center';ctx.fillText('No drawdown in these observed minutes',left+pw/2,ddTop+ddHeight/2);ctx.textAlign='left';}
  }
}
const performanceChart=new AccountPerformanceChart($('#performance-chart'));

/* Small local candlestick renderer. No third-party scripts or remote asset calls. */
class CandleChart {
  constructor(canvas,symbol){this.canvas=canvas;this.symbol=symbol;this.context=canvas.getContext('2d');this.candles=[];this.ema=[];this.stop=null;this.entry=null;this.count=85;this.offset=0;this.hover=null;this.drag=null;this.interval=14400;this.resizeObserver=new ResizeObserver(()=>this.draw());this.resizeObserver.observe(canvas.parentElement);canvas.addEventListener('wheel',event=>{if(!this.candles.length)return;event.preventDefault();const amount=event.deltaY>0?1.13:.88;this.count=Math.round(Math.max(18,Math.min(this.candles.length,this.count*amount)));this.offset=Math.min(this.offset,Math.max(0,this.candles.length-this.count));this.draw();},{passive:false});canvas.addEventListener('pointermove',event=>{const rect=canvas.getBoundingClientRect();this.hover={x:event.clientX-rect.left,y:event.clientY-rect.top};if(this.drag){const plot=Math.max(1,rect.width-67);const movement=Math.round((event.clientX-this.drag.x)/(plot/this.count));this.offset=Math.max(0,Math.min(this.candles.length-this.count,this.drag.offset+movement));}this.draw();});canvas.addEventListener('pointerleave',()=>{if(!this.drag){this.hover=null;this.draw();}});canvas.addEventListener('pointerdown',event=>{if(event.pointerType==='touch')return;this.drag={x:event.clientX,offset:this.offset};canvas.setPointerCapture(event.pointerId);});canvas.addEventListener('pointerup',event=>{this.drag=null;if(canvas.hasPointerCapture(event.pointerId))canvas.releasePointerCapture(event.pointerId);this.draw();});canvas.addEventListener('pointercancel',()=>{this.drag=null;this.hover=null;this.draw();});canvas.addEventListener('dblclick',()=>this.reset());}
  setData(data,interval){const raw=Array.isArray(data.candles)?data.candles:[];const map=new Map();for(const row of raw){const timestamp=numeric(row.time??row.timestamp);const o=numeric(row.open),h=numeric(row.high),l=numeric(row.low),c=numeric(row.close);if(timestamp===null||[o,h,l,c].includes(null)||h<Math.max(o,c)||l>Math.min(o,c)||l>h)continue;const time=timestamp>1e11?Math.floor(timestamp/1000):timestamp;map.set(time,{time,open:o,high:h,low:l,close:c,volume:numeric(row.volume)||0});}this.candles=[...map.values()].sort((a,b)=>a.time-b.time);this.ema=(data.ema||[]).map(row=>({time:Number(row.time)>1e11?Number(row.time)/1000:Number(row.time),value:Number(row.value)})).filter(row=>Number.isFinite(row.time)&&Number.isFinite(row.value));this.interval=Number(interval)*60;this.offset=Math.min(this.offset,Math.max(0,this.candles.length-this.count));this.draw();}
  reset(){this.count=Math.min(85,Math.max(18,this.candles.length));this.offset=0;this.hover=null;this.draw();}
  draw(){const canvas=this.canvas,rect=canvas.getBoundingClientRect(),w=rect.width,h=rect.height;if(!w||!h)return;const dpr=Math.min(2,window.devicePixelRatio||1);if(canvas.width!==Math.round(w*dpr)||canvas.height!==Math.round(h*dpr)){canvas.width=Math.round(w*dpr);canvas.height=Math.round(h*dpr);}const ctx=this.context;ctx.setTransform(dpr,0,0,dpr,0,0);ctx.clearRect(0,0,w,h);if(!this.candles.length)return;
    const padding={top:24,left:7,right:62,bottom:30};const pw=w-padding.left-padding.right,ph=h-padding.top-padding.bottom;if(pw<20||ph<20)return;const end=Math.max(1,this.candles.length-this.offset),start=Math.max(0,end-this.count),data=this.candles.slice(start,end),n=data.length;if(!n)return;const minTime=data[0].time,maxTime=data[n-1].time,ema=this.ema.filter(p=>p.time>=minTime&&p.time<=maxTime);let low=Math.min(...data.map(c=>c.low)),high=Math.max(...data.map(c=>c.high));for(const p of ema){low=Math.min(low,p.value);high=Math.max(high,p.value);}const range=high-low||high*.01||1;low-=range*.12;high+=range*.12;const py=value=>padding.top+(high-value)/(high-low)*ph,step=pw/n,px=i=>padding.left+(i+.5)*step;
    ctx.font='8px ui-monospace, monospace';ctx.textBaseline='middle';ctx.fillStyle='#657361';ctx.strokeStyle='#2a3328';ctx.lineWidth=.5;
    for(let i=0;i<=4;i++){const y=padding.top+ph*i/4,value=high-(high-low)*i/4;ctx.beginPath();ctx.moveTo(padding.left,y);ctx.lineTo(w-padding.right,y);ctx.stroke();ctx.fillText(money(value,value<10?3:1),w-padding.right+8,y);}
    const labelCount=w<400?3:4;ctx.textAlign='center';for(let i=0;i<labelCount;i++){const index=Math.floor((n-1)*i/(labelCount-1)),x=px(index),time=data[index].time;ctx.beginPath();ctx.moveTo(x,padding.top);ctx.lineTo(x,h-padding.bottom);ctx.stroke();const d=new Date(time*1000);const label=this.interval>=3600?`${String(d.getUTCDate()).padStart(2,'0')} ${d.toLocaleString('en-GB',{month:'short',timeZone:'UTC'})}`:d.toISOString().slice(11,16);ctx.fillText(label,x,h-12);}ctx.textAlign='left';
    const maxVolume=Math.max(...data.map(c=>c.volume),1);ctx.save();ctx.beginPath();ctx.rect(padding.left,padding.top,pw,ph);ctx.clip();
    for(let i=0;i<n;i++){const candle=data[i],up=candle.close>=candle.open,color=up?'#a5cc82':'#a97465',x=px(i),body=Math.max(1,Math.min(9,step*.65));const volumeHeight=(candle.volume/maxVolume)*ph*.13;ctx.fillStyle=up?'#9ac77214':'#c2806e14';ctx.fillRect(x-body/2,padding.top+ph-volumeHeight,body,volumeHeight);ctx.strokeStyle=color;ctx.lineWidth=Math.max(.8,Math.min(1.3,step*.1));ctx.beginPath();ctx.moveTo(x,py(candle.high));ctx.lineTo(x,py(candle.low));ctx.stroke();ctx.fillStyle=color;const top=py(Math.max(candle.open,candle.close)),bottom=py(Math.min(candle.open,candle.close));ctx.fillRect(x-body/2,top,body,Math.max(1,bottom-top));}
    if(ema.length>1){const byTime=new Map(data.map((c,i)=>[c.time,i]));ctx.beginPath();ctx.strokeStyle='#b0a0d2';ctx.lineWidth=1.25;let first=true;for(const item of ema){const index=byTime.get(item.time);if(index===undefined)continue;const x=px(index),y=py(item.value);if(first){ctx.moveTo(x,y);first=false;}else ctx.lineTo(x,y);}ctx.stroke();}
    if(this.stop!==null&&this.stop>low&&this.stop<high){ctx.setLineDash([5,4]);ctx.strokeStyle='#dfa873';ctx.lineWidth=1;ctx.beginPath();ctx.moveTo(padding.left,py(this.stop));ctx.lineTo(w-padding.right,py(this.stop));ctx.stroke();ctx.setLineDash([]);ctx.fillStyle='#dfa873';ctx.font='8px ui-monospace, monospace';ctx.fillText(`STOP ${money(this.stop)}`,padding.left+5,py(this.stop)-8);}
    if(this.entry!==null&&this.entry>low&&this.entry<high){ctx.setLineDash([2,4]);ctx.strokeStyle='#91a68a';ctx.lineWidth=.7;ctx.beginPath();ctx.moveTo(padding.left,py(this.entry));ctx.lineTo(w-padding.right,py(this.entry));ctx.stroke();ctx.setLineDash([]);}
    const last=data[n-1];ctx.setLineDash([2,3]);ctx.strokeStyle=last.close>=last.open?'#91b47177':'#b07c6a77';ctx.beginPath();ctx.moveTo(padding.left,py(last.close));ctx.lineTo(w-padding.right,py(last.close));ctx.stroke();ctx.setLineDash([]);ctx.restore();
    const lastColor=last.close>=last.open?'#a5cc82':'#bf8976';ctx.fillStyle=lastColor;ctx.fillRect(w-padding.right+3,py(last.close)-8,padding.right-5,16);ctx.fillStyle='#172015';ctx.font='8px ui-monospace, monospace';ctx.fillText(money(last.close,last.close<10?3:1),w-padding.right+7,py(last.close));
    let selected=last;
    if(this.hover&&this.hover.x>=padding.left&&this.hover.x<=w-padding.right&&this.hover.y>=padding.top&&this.hover.y<=h-padding.bottom){const index=Math.min(n-1,Math.max(0,Math.floor((this.hover.x-padding.left)/step)));selected=data[index];const x=px(index),y=this.hover.y;ctx.save();ctx.setLineDash([3,3]);ctx.strokeStyle='#a8b69d88';ctx.lineWidth=.7;ctx.beginPath();ctx.moveTo(x,padding.top);ctx.lineTo(x,h-padding.bottom);ctx.moveTo(padding.left,y);ctx.lineTo(w-padding.right,y);ctx.stroke();ctx.setLineDash([]);ctx.fillStyle='#d3dfc7';ctx.fillRect(w-padding.right+3,y-8,padding.right-5,16);ctx.fillStyle='#172015';ctx.fillText(money(high-(y-padding.top)/ph*(high-low),1),w-padding.right+7,y);const label=dateLabel(selected.time,true),width=ctx.measureText(label).width+14,lx=Math.max(padding.left,Math.min(x-width/2,w-padding.right-width));ctx.fillStyle='#34432c';ctx.fillRect(lx,h-padding.bottom+4,width,19);ctx.fillStyle='#d4e3c6';ctx.fillText(label,lx+7,h-padding.bottom+14);ctx.restore();}
    ctx.font=`${w<360?6.5:7.5}px ui-monospace, monospace`;ctx.fillStyle='#91a087';ctx.textAlign='left';ctx.fillText(`O ${money(selected.open)}   H ${money(selected.high)}   L ${money(selected.low)}   C ${money(selected.close)}`,padding.left+4,10);
  }
}
const charts={BTCUSDT:new CandleChart($('#btc-chart'),'BTCUSDT'),ETHUSDT:new CandleChart($('#eth-chart'),'ETHUSDT')};
async function loadCharts(force=false){
  if(store.chartRefreshing&&!force)return;store.chartRefreshing=true;const interval=store.interval;
  $$('.ema-legend').forEach(el=>el.classList.toggle('hidden',interval!=='240'));
  await Promise.allSettled(['BTCUSDT','ETHUSDT'].map(async symbol=>{const prefix=symbol==='BTCUSDT'?'btc':'eth',empty=$(`#${prefix}-chart-empty`);try{const data=await api(`/api/candles?symbol=${symbol}&interval=${interval}`);if(interval!==store.interval)return;charts[symbol].setData(data,interval);const count=charts[symbol].candles.length;empty.classList.toggle('hidden',count>0);if(!count)empty.innerHTML='<p>No complete candles are available yet.</p>';const last=charts[symbol].candles.at(-1);setText(`#${prefix}-chart-time`,last?`${dateLabel(last.time,true)} UTC · ${data.source||'Bybit'}`:'No candle history');}catch(error){if(error.status===401)return;if(interval!==store.interval)return;empty.classList.remove('hidden');empty.innerHTML=`<p>${escapeHTML(error.message)}</p>`;setText(`#${prefix}-chart-time`,'Chart update unavailable');}}));
  store.chartRefreshing=false;
}
async function refreshState(){
  if(store.refreshing||store.explicitLogout)return;store.refreshing=true;const epoch=store.sessionEpoch;
  try{const data=await api('/api/state');if(epoch!==store.sessionEpoch||store.explicitLogout)return;hideLogin();renderState(data);return data;}
  catch(error){store.activationVerified=false;if(error.status!==401){connection('error','Connection interrupted');banner('Connection interrupted. Values may be stale. Controls require a fresh server check.');if(!store.authChecked){store.authChecked=true;setText('#login-error',error.message);}if($('#live-dialog').open){$('#confirm-live').disabled=true;setText('#live-readiness','The service is unavailable. Refresh before enabling trading.');}}}
  finally{store.refreshing=false;}
}
async function refreshAll(){if(!store.authenticated)return;$('#refresh').classList.add('spinning');await refreshState();if(store.authenticated)await Promise.allSettled([loadCharts(),loadRecentTrades(),loadEvents(),loadResearch(),loadPerformance()]);$('#refresh').classList.remove('spinning');}

$('#login-form').addEventListener('submit',async event=>{event.preventDefault();const password=$('#login-password').value;if(!password)return;$('#login-submit').disabled=true;setText('#login-error','');try{await api('/api/login',{method:'POST',body:JSON.stringify({password})});store.explicitLogout=false;hideLogin();await refreshAll();await Promise.allSettled([loadConfig(),loadPresets()]);}catch(error){setText('#login-error',error.status===401?'Incorrect password or expired access.':error.message);}finally{$('#login-submit').disabled=false;}});
$('#logout').addEventListener('click',async()=>{store.explicitLogout=true;showLogin();try{await api('/api/logout',{method:'POST'});}catch(error){if(error.status!==401)toast('Could not end the server session. Close this tab and try again.',true);}store.state=null;store.config=null;store.configDirty=false;});
window.addEventListener('hashchange',()=>navigate(location.hash.slice(1)));
$$('[data-nav]').forEach(button=>button.addEventListener('click',()=>{location.hash=button.dataset.nav;}));
$$('[data-interval]').forEach(button=>button.addEventListener('click',()=>{if(store.interval===button.dataset.interval)return;store.interval=button.dataset.interval;$$('[data-interval]').forEach(b=>b.classList.toggle('active',b===button));Object.values(charts).forEach(chart=>{chart.candles=[];chart.ema=[];chart.offset=0;chart.draw();});for(const prefix of ['btc','eth']){$(`#${prefix}-chart-empty`).innerHTML='<span class="loading-ring"></span><p>Loading market candles</p>';$(`#${prefix}-chart-empty`).classList.remove('hidden');}if(store.authenticated)loadCharts(true);}));
$$('.chart-reset').forEach(button=>button.addEventListener('click',()=>charts[button.dataset.chart].reset()));
$$('[data-source]').forEach(button=>button.addEventListener('click',()=>{store.source=button.dataset.source;$$('[data-source]').forEach(b=>b.classList.toggle('active',b===button));store.trades=[];renderTrades();loadTrades();}));
$('#trade-search').addEventListener('input',renderTrades);
$('#export-trades').addEventListener('click',exportTrades);
$$('[data-performance-range]').forEach(button=>button.addEventListener('click',()=>selectPerformanceRange(button.dataset.performanceRange)));
$$('[data-performance-line]').forEach(button=>button.addEventListener('click',()=>{const key=button.dataset.performanceLine==='equity'?'equityVisible':'walletVisible';accountPerformance[key]=!accountPerformance[key];button.setAttribute('aria-pressed',String(accountPerformance[key]));performanceChart.draw();}));
$('#performance-export').addEventListener('click',exportPerformance);
$('#config-form').addEventListener('input',()=>{store.configDirty=true;setText('#config-feedback','Unsaved changes.');renderMakerPolicy();});
$('#config-form').addEventListener('submit',saveConfig);
$('#reload-config').addEventListener('click',()=>{if(store.configDirty&&!window.confirm('Discard the editor changes and reload the currently applied configuration?'))return;loadConfig(true);});
$('#config-preset').addEventListener('change',event=>{configLibrary.selected=event.target.value;const preset=selectedPreset();$('#preset-name').value=preset?.name||'';renderPresetLibrary();});
$('#load-preset').addEventListener('click',()=>{const preset=selectedPreset();if(preset)loadConfigDraft(preset.config,`“${preset.name}”`);});
$('#load-default-config').addEventListener('click',()=>{if(configLibrary.defaults)loadConfigDraft(configLibrary.defaults,'Default maker configuration');});
$('#create-preset').addEventListener('click',()=>savePreset(false));
$('#update-preset').addEventListener('click',()=>savePreset(true));
$('#delete-preset').addEventListener('click',deletePreset);
$('#refresh').addEventListener('click',refreshAll);
$$('[data-live-button]').forEach(button=>button.addEventListener('click',openLiveDialog));
$$('[data-close-dialog]').forEach(button=>button.addEventListener('click',()=>$('#live-dialog').close()));
$('#live-confirmation').addEventListener('input',renderLiveSummary);
$('#live-form').addEventListener('submit',event=>{event.preventDefault();if($('#confirm-live').disabled)return;control('enable_live',$('#live-confirmation').value);});
$('#pause-resume').addEventListener('click',()=>control(store.state?.entries_paused?'resume':'pause'));
$('#disable-live').addEventListener('click',()=>control('disable_live'));
document.addEventListener('visibilitychange',()=>{if(!document.hidden&&store.authenticated)refreshAll();});
window.addEventListener('online',()=>{if(store.authenticated)refreshAll();});
window.addEventListener('offline',()=>{store.activationVerified=false;connection('error','Browser offline');banner('Your browser is offline. Displayed values are stale; controls are unavailable.');$('#confirm-live').disabled=true;accountPerformance.error='Browser offline';renderPerformanceStatus();});

navigate(location.hash.slice(1));updateClock();
setInterval(updateClock,1000);
setInterval(()=>{if(store.authenticated&&!document.hidden)refreshState();},10000);
setInterval(()=>{if(store.authenticated&&!document.hidden){loadCharts();loadRecentTrades();loadEvents();}},45000);
setInterval(()=>{if(store.authenticated&&!document.hidden&&store.page==='overview')loadPerformance();},45000);
(async()=>{await refreshState();if(store.authenticated)await Promise.allSettled([loadCharts(),loadRecentTrades(),loadEvents(),loadResearch(),loadConfig(),loadPresets(),loadPerformance()]);})();
