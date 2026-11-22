function cssId(s){ return s.replace(/[^a-zA-Z0-9]/g,'_'); }

async function loadHolidays(){
  try{
    const {holidays}=await api('/api/holidays');
    const tb=$('holiday-rows');
    if(!holidays.length){ tb.innerHTML='<tr><td class="muted">None scheduled.</td></tr>'; return; }
    const fmt=d=>new Date(d+'T00:00:00').toLocaleDateString([], {weekday:'short', month:'short', day:'numeric', year:'numeric'});
    tb.innerHTML=holidays.map(h=>`<tr><td style="white-space:nowrap">${fmt(h.date)}</td>
      <td class="muted">${h.name}</td></tr>`).join('');
  }catch(e){}
}

async function refreshAll(){ await Promise.all([loadContracts(), refreshStatus()]); await loadChart(); }

// ── Snapshot import ────────────────────────────────────
function processBlob(blob){
  const zone=$('paste-zone'); zone.classList.add('processing');
  $('paste-text').textContent='Analyzing screenshot with AI…';
  const reader=new FileReader();
  reader.onload=()=>sendScreenshot(reader.result);
  reader.readAsDataURL(blob);
}
async function sendScreenshot(dataUrl){
  const zone=$('paste-zone');
  try{
    const d=await api('/api/import-screenshot',{method:'POST',
      headers:{'Content-Type':'application/json'}, body:JSON.stringify({image:dataUrl})});
    if(!d.contracts || !d.contracts.length){ toast('No options detected in the screenshot.'); }
    else showImportModal(d.contracts);
  }catch(e){ toast('Import failed: '+e.message); }
  finally{ zone.classList.remove('processing');
    $('paste-text').textContent='📋 Paste an options screenshot (⌘V), drag an image here, or click to upload'; }
}
function showImportModal(items){
  importCandidates=items;
  const symbols=[...new Set(items.map(c=>c.symbol))].join('/');
  $('import-body').innerHTML =
    `<label>Strategy name (all imported legs go into this strategy)</label>
     <input id="import-strategy" value="${symbols}" style="width:100%;margin-bottom:12px">
     <p class="muted" style="margin:0 0 6px">Detected ${items.length} option contract(s):</p>`+
    items.map((c,i)=>{
      const q = Number(c.quantity); const short = q<0;
      return `<label style="display:flex;gap:8px;align-items:center;margin:6px 0;color:var(--text)">
      <input type="checkbox" data-i="${i}" checked>
      <select data-side="${i}" style="padding:2px 4px">
        <option value="long" ${short?'':'selected'}>Long</option>
        <option value="short" ${short?'selected':''}>Short</option>
      </select>
      ×<input data-qty="${i}" type="number" min="1" value="${Math.abs(q)||1}" style="width:52px;padding:2px 4px">
      ${c.symbol} ${c.expiration} ${(+c.strike)||'?'} ${(c.option_type||'').toUpperCase()}</label>`;}).join('');
  $('import-modal').classList.add('show');
}
function closeModal(){ $('import-modal').classList.remove('show'); }
$('import-confirm').onclick=async()=>{
  const chosen=[...document.querySelectorAll('#import-body input[data-i]:checked')].map(cb=>{
    const i=cb.dataset.i;
    const side=document.querySelector(`[data-side="${i}"]`).value;
    const qty=document.querySelector(`[data-qty="${i}"]`).value;
    return {...importCandidates[i], side, quantity:qty};
  });
  if(!chosen.length){ closeModal(); return; }
  const strategy=($('import-strategy').value||'').trim();
  const d=await api('/api/contracts/bulk',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({contracts:chosen, strategy})});
  closeModal(); await refreshAll(); toast('Added '+d.added+' contract(s).');
};

refreshAll();
loadHolidays();
setInterval(refreshStatus, 30000);
// No new data arrives while the market is closed, so don't keep re-plotting;
// resume automatically once it reopens. (Manual actions/range changes still plot.)
setInterval(()=>{ loadContracts(); if(marketOpen) loadChart(); }, 60000);
