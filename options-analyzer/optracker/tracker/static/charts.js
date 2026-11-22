// Format a signed net price: + is a debit (you pay), - is a credit (you receive).
function fmtNet(v){ return v>=0 ? '$'+v.toFixed(2)+' Dr' : '$'+(-v).toFixed(2)+' Cr'; }

function netSummary(st){
  const p = st.price||[]; const last = p[p.length-1];
  const cb = st.cost_basis!=null ? ` · cost ${fmtNet(st.cost_basis)}` : '';
  if(!last) return 'no quotes yet'+cb;
  return `mid ${fmtNet(last.mid)} · buy ${fmtNet(last.buy)} · sell ${fmtNet(last.sell)}${cb}`;
}

// Build a category-axis chart: sessions are drawn adjacent (no time gap), with
// boundary indices where the market was closed between two consecutive scans.
function buildChart(st){
  const price = st.price||[], vol = st.combined_volume||[], proj = st.projection||[];
  const projMap={}; proj.forEach(p=>projMap[p.t]=p);
  const labels = [...new Set([...price.map(p=>p.t), ...vol.map(p=>p.t),
                              ...proj.map(p=>p.t)])].sort();
  const priceMap={}; price.forEach(p=>priceMap[p.t]=p);
  const volMap={};  vol.forEach(p=>volMap[p.t]=p.vol);

  const line=(key,label,color,dash,w)=>({
    label, yAxisID:'yPrice', type:'line', tension:.2,
    borderColor:color, backgroundColor:'transparent', borderWidth:w,
    borderDash:dash, pointRadius:0, spanGaps:true,
    data: labels.map(t=> priceMap[t] ? priceMap[t][key] : null),
  });
  const datasets = [
    line('buy','Buy (to open)','#ef4444',[5,3],1.5),
    line('mid','Net mid','#00c8ff',[],2.5),
    line('sell','Sell (to close)','#22c55e',[5,3],1.5),
    line('model','Black-Scholes','#a855f7',[6,3],2),
    { label:'Combined volume', yAxisID:'yVol', type:'line', tension:.2,
      borderColor:'rgba(139,152,168,.9)', backgroundColor:'rgba(139,152,168,.10)',
      borderWidth:1.5, pointRadius:0, spanGaps:true, fill:true,
      data: labels.map(t=> volMap[t]!=null ? volMap[t] : null) },
  ];
  // Forward projection (theta decay) + ±1σ underlying band. The line and band
  // are anchored to the last actual Black-Scholes value so they emanate from it.
  if(proj.length){
    let anchor=null;
    for(let i=price.length-1;i>=0;i--){ if(price[i].model!=null){ anchor=price[i]; break; } }
    const projAt=(t,key)=> (anchor && t===anchor.t) ? anchor.model
                          : (projMap[t] ? projMap[t][key] : null);
    // Band edges first (lo then hi) so the hi dataset can fill down to lo.
    datasets.push(
      { label:'·projlo', yAxisID:'yPrice', type:'line', tension:.2,
        borderColor:'transparent', pointRadius:0, spanGaps:true,
        data: labels.map(t=>projAt(t,'proj_lo')) },
      { label:'±1σ range', yAxisID:'yPrice', type:'line', tension:.2, fill:'-1',
        borderColor:'rgba(168,85,247,.25)', backgroundColor:'rgba(168,85,247,.10)',
        borderWidth:1, pointRadius:0, spanGaps:true,
        data: labels.map(t=>projAt(t,'proj_hi')) },
      { label:'BS projection', yAxisID:'yPrice', type:'line', tension:.2,
        borderColor:'#a855f7', backgroundColor:'transparent', borderWidth:1.5,
        borderDash:[2,3], pointRadius:0, spanGaps:true,
        data: labels.map(t=>projAt(t,'proj')) },
    );
  }
  // Pale, low-visibility cost-basis reference lines spanning all labels.
  const cb = st.cost_basis;
  if(cb!=null && labels.length){
    const ref=(y,label,alpha,dash)=>({ label, yAxisID:'yPrice', type:'line',
      borderColor:`rgba(230,237,243,${alpha})`, borderWidth:1, borderDash:dash,
      pointRadius:0, spanGaps:true, data: labels.map(()=>y) });
    // '·'-prefixed labels are hidden from the legend (see chartOptions filter).
    datasets.push(
      ref(cb,'Cost basis',0.45,[]),
      ref(cb*1.10,'±10%',0.22,[4,4]), ref(cb*0.90,'·10',0.22,[4,4]),
      ref(cb*1.50,'±50%',0.13,[2,4]), ref(cb*0.50,'·50',0.13,[2,4]),
    );
  }
  // Session dividers within history; one seam divider where projection starts.
  const projStart = labels.findIndex(t=>projMap[t]);
  const lastHist = projStart===-1 ? labels.length : projStart;
  const boundaries=[];
  for(let i=1;i<lastHist;i++){
    if(new Date(labels[i]) - new Date(labels[i-1]) > GAP_MS) boundaries.push(i);
  }
  if(projStart>0) boundaries.push(projStart);
  return {labels, datasets, boundaries};
}

async function loadChart(){
  const d = await api('/api/series?range='+curRange);
  const wrap = $('charts');
  const names = d.strategies.map(s=>s.name);

  if(!names.length){
    Object.values(charts).forEach(c=>c.destroy()); charts={};
    wrap.innerHTML = '<p class="muted">No data yet — add contracts and scan.</p>';
    return;
  }
  if(wrap.querySelector('p.muted')) wrap.innerHTML='';

  // Remove panels for strategies that no longer exist.
  Object.keys(charts).forEach(name=>{
    if(!names.includes(name)){ charts[name].destroy(); delete charts[name];
      const el=document.getElementById('panel-'+cssId(name)); if(el) el.remove(); }
  });

  d.strategies.forEach(st=>{
    const id = cssId(st.name);
    let panel = document.getElementById('panel-'+id);
    const sub = `· ${st.legs.length} leg(s) · <span style="color:#c9d4e0">${netSummary(st)}</span>`;
    if(!panel){
      panel = document.createElement('div');
      panel.id = 'panel-'+id;
      panel.style.marginTop = '18px';
      panel.innerHTML = `<div style="font-size:13px;font-weight:600;margin-bottom:6px">
        ${st.name} <span class="muted sub" style="font-weight:400">${sub}</span></div>
        <div class="chart-wrap" style="height:320px"><canvas id="cv-${id}"></canvas></div>`;
      wrap.appendChild(panel);
    } else {
      panel.querySelector('span.sub').innerHTML = sub;
    }
    const built = buildChart(st);
    if(charts[st.name]){
      const c=charts[st.name];
      c.data.labels = built.labels;
      c.data.datasets = built.datasets;
      c.options.plugins.sessionDividers = { boundaries: built.boundaries };
      c.update();
    } else {
      const opts = chartOptions();
      opts.plugins.sessionDividers = { boundaries: built.boundaries };
      charts[st.name] = new Chart(document.getElementById('cv-'+id),
        { data:{ labels: built.labels, datasets: built.datasets }, options: opts });
    }
  });
}

