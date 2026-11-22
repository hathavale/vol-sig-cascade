const $ = id => document.getElementById(id);
let curRange = "5d", importCandidates = [], marketOpen = false;

const PALETTE = ["#00c8ff","#22c55e","#eab308","#f472b6","#a78bfa","#fb923c","#34d399","#60a5fa","#f87171"];

// A scan gap larger than this marks a market-closed period (overnight / weekend).
// The two sessions are drawn adjacent (closed time compressed out) with a
// vertical gray divider at the boundary.
const SCAN_INTERVAL_MIN = window.SCAN_INTERVAL_MIN;
const GAP_MS = SCAN_INTERVAL_MIN * 60000 * 2.5;

function toast(msg, ms=2600){ const t=$('toast'); t.textContent=msg; t.classList.add('show');
  clearTimeout(t._t); t._t=setTimeout(()=>t.classList.remove('show'), ms); }

async function api(url, opts){ const r=await fetch(url, opts);
  if(r.status===401){ window.location='/login'; throw new Error('Unauthorized'); }
  const d=await r.json();
  if(!r.ok) throw new Error(d.error||('HTTP '+r.status)); return d; }

// ── Status ─────────────────────────────────────────────
async function refreshStatus(){
  try{ const s=await api('/api/status');
    marketOpen = !!s.market_open;
    $('mkt').innerHTML = `<span class="dot ${marketOpen?'open':'closed'}"></span>Market ${marketOpen?'open':'closed'}`;
    $('last').textContent = 'last scan: ' + (s.last_run ? new Date(s.last_run).toLocaleString() : '—');
    // Don't call Alpha Vantage while closed — disable the manual scan button.
    const sb=$('scan-now');
    sb.disabled = !marketOpen;
    sb.title = marketOpen ? 'Scan now' : 'Market closed — scanning paused to save API calls';
  }catch(e){}
}

// ── Contracts ──────────────────────────────────────────
async function loadContracts(){
  const {contracts} = await api('/api/contracts');
  $('count').textContent = contracts.length;
  const tb=$('rows');
  if(!contracts.length){ tb.innerHTML='<tr><td colspan="9" class="muted">No contracts yet.</td></tr>'; return; }
  // Cost basis is a single value per strategy — take the one leg that carries it.
  const cbByStrat={};
  contracts.forEach(c=>{ const g=c.strategy||c.symbol;
    if(c.cost_basis!=null && cbByStrat[g]==null) cbByStrat[g]=+c.cost_basis; });
  const seen=new Set();
  tb.innerHTML = contracts.map(c=>{
    const g=c.strategy||c.symbol;
    const firstOfStrat=!seen.has(g); seen.add(g);
    const short = c.side==='short';
    const pos = (short?'−':'+')+(+c.quantity||1);
    const cbCell = firstOfStrat
      ? `<input class="cb-input" data-strategy="${g.replace(/"/g,'&quot;')}" type="number" step="0.01"
           value="${cbByStrat[g]??''}" placeholder="—" style="width:78px;text-align:right"
           title="One cost basis for the whole ${g} strategy">`
      : `<span class="muted" style="opacity:.35" title="uses the strategy's cost basis">↑</span>`;
    return `<tr>
    <td><strong>${g}</strong></td>
    <td>${c.contract_id||c.label}</td>
    <td><span class="tag ${short?'put':'call'}">${short?'SHORT':'LONG'}</span></td>
    <td class="num">${pos}</td>
    <td><span class="tag ${c.option_type}">${c.option_type.toUpperCase()}</span></td>
    <td class="num">${(+c.strike).toLocaleString()}</td>
    <td>${c.expiration}</td>
    <td class="num">${cbCell}</td>
    <td class="num"><button data-del="${c.id}">✕</button></td>
  </tr>`;}).join('');
  tb.querySelectorAll('[data-del]').forEach(b=>b.onclick=async()=>{
    await api('/api/contracts/'+b.dataset.del,{method:'DELETE'}); await refreshAll(); toast('Removed.');
  });
}

async function addContract(){
  const body={ symbol:$('f-symbol').value, option_type:$('f-type').value,
    strike:$('f-strike').value, expiration:$('f-exp').value, strategy:$('f-strategy').value,
    side:$('f-side').value, quantity:$('f-qty').value };
  if(!body.symbol||!body.strike||!body.expiration){ toast('Fill symbol, strike, expiration.'); return; }
  try{ await api('/api/contracts',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    $('f-symbol').value=$('f-strike').value=''; await refreshAll(); toast('Contract added.');
  }catch(e){ toast(e.message); }
}

// ── Charts (one per strategy) ──────────────────────────
let charts = {};   // strategy name -> Chart instance

// Draw a vertical gray divider at each market-closed boundary (chart.$boundaries
// holds the category indices where a new session starts).
Chart.register({
  id:'sessionDividers',
  afterDatasetsDraw(chart){
    const bs = (chart.options.plugins.sessionDividers || {}).boundaries || [];
    if(!bs.length) return;
    const x=chart.scales.x, {top,bottom}=chart.chartArea, ctx=chart.ctx;
    ctx.save(); ctx.strokeStyle='rgba(160,170,185,0.7)'; ctx.lineWidth=1;
    bs.forEach(i=>{
      const px=(x.getPixelForValue(i-1)+x.getPixelForValue(i))/2;
      ctx.beginPath(); ctx.moveTo(px, top); ctx.lineTo(px, bottom); ctx.stroke();
    });
    ctx.restore();
  }
});

function fmtLabel(iso){
  return new Date(iso).toLocaleString([], {month:'numeric', day:'numeric', hour:'numeric', minute:'2-digit'});
}

function chartOptions(){
  return {
    responsive:true, maintainAspectRatio:false, animation:false,
    interaction:{ mode:'index', intersect:false },
    scales:{
      x:{ type:'category',
          ticks:{ color:'#8b98a8', maxRotation:0, autoSkip:true, maxTicksLimit:8,
            callback:function(v){ return fmtLabel(this.getLabelForValue(v)); } },
          grid:{ color:'rgba(255,255,255,.04)' } },
      yPrice:{ position:'left', title:{display:true,text:'Net strategy price ($)',color:'#8b98a8'},
          ticks:{ color:'#8b98a8' }, grid:{ color:'rgba(255,255,255,.05)' } },
      yVol:{ position:'right', title:{display:true,text:'Volume (Σ legs)',color:'#8b98a8'},
          ticks:{ color:'#8b98a8' }, grid:{ drawOnChartArea:false }, beginAtZero:true },
    },
    plugins:{
      legend:{ labels:{ color:'#e6edf3', boxWidth:12, filter:(item)=>!item.text.startsWith('·') } },
      tooltip:{ callbacks:{ title:(items)=> items.length ? new Date(items[0].label).toLocaleString() : '' } },
    },
  };
}

