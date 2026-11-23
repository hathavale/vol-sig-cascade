// ── View tabs + Price surface tab (F10) ────────────────
// Tab panes are #view-<name>; Stage 5 adds 'skew' and 'help' to VIEWS.
let surfacesLoaded=false;
const VIEWS = ['tracker','surface'];
function showView(v){
  VIEWS.forEach(name=> $('view-'+name).style.display = name===v ? '' : 'none');
  document.querySelectorAll('#view-tabs button').forEach(b=>
    b.classList.toggle('active', b.dataset.v===v));
  // Lazy: Plotly (~3.5 MB) only loads on first open.
  if(v==='surface' && !surfacesLoaded){ surfacesLoaded=true; loadSurfaces(); }
}
document.querySelectorAll('#view-tabs button').forEach(b=>b.onclick=()=>showView(b.dataset.v));


function loadPlotly(){
  return window.Plotly ? Promise.resolve() : new Promise((res,rej)=>{
    const s=document.createElement('script');
    s.src='https://cdn.jsdelivr.net/npm/plotly.js-dist-min@2.35.2/plotly.min.js';
    s.onload=res; s.onerror=()=>rej(new Error('could not load Plotly'));
    document.head.appendChild(s);
  });
}

async function loadSurfaces(){
  const wrap=$('surfaces');
  wrap.innerHTML='<p class="muted" style="margin-top:12px">Loading…</p>';
  try{
    const [d]=await Promise.all([api('/api/surface'), loadPlotly()]);
    if(!d.strategies.length){
      wrap.innerHTML='<p class="muted" style="margin-top:12px">No positions yet — add contracts on the Tracker tab.</p>';
      return;
    }
    wrap.innerHTML='';
    d.strategies.forEach(st=>{
      const box=document.createElement('div');
      box.style.marginTop='18px';
      const legTxt=st.legs.map(l=>l.label).join(' · ');
      box.innerHTML=`<div style="font-size:13px;font-weight:600;margin-bottom:6px">${st.name}
        <span class="muted" style="font-weight:400">· ${legTxt}</span></div>`;
      const plot=document.createElement('div');
      if(st.error){
        plot.innerHTML=`<p class="muted" style="margin:4px 0 0">${st.error}</p>`;
        box.appendChild(plot); wrap.appendChild(box); return;
      }
      box.appendChild(volControls(st, plot));
      plot.style.height='480px';
      box.appendChild(plot); wrap.appendChild(box);
      renderSurface(plot, st);
    });
  }catch(e){ wrap.innerHTML=`<p class="muted" style="margin-top:12px">Failed to load surfaces: ${e.message}</p>`; }
}

// Per-position IV slider: centered on the vol captured at the last scan,
// ±25 vol points, clamped below at the model's minimum vol. Moving it
// reprices the surface server-side (parallel shift, per-leg skew preserved);
// Reset snaps back to the captured vol instantly from the cached original.
function volControls(st, plot){
  const vol0=st.vol, lo=Math.max(st.min_vol||0.01, vol0-0.25), hi=vol0+0.25;
  const row=document.createElement('div');
  row.className='row';
  row.style.cssText='align-items:center;gap:10px;margin:0 0 6px';
  row.innerHTML=`<span class="muted" style="font-size:11px">IV</span>
    <input type="range" min="${lo.toFixed(4)}" max="${hi.toFixed(4)}" step="0.005"
      value="${vol0}" style="flex:1;max-width:340px;accent-color:var(--accent)">
    <span class="vol-read" style="font-variant-numeric:tabular-nums;font-size:12px;min-width:110px"></span>
    <button style="padding:4px 10px;font-size:12px">Reset</button>`;
  const slider=row.querySelector('input'),
        read=row.querySelector('.vol-read'),
        btn=row.querySelector('button');
  const orig={...st};   // unshifted surface, for instant reset
  let seq=0, timer=null;
  const fmt=v=>{
    const d=v-vol0;
    return (v*100).toFixed(1)+'%'+(Math.abs(d)<0.0005?' (current)'
      :` (${d>0?'+':'−'}${Math.abs(d*100).toFixed(1)} pts)`);
  };
  read.textContent=fmt(vol0);
  async function reprice(shift){
    const mySeq=++seq;
    try{
      const d=await api('/api/surface?strategy='+encodeURIComponent(st.name)
                        +'&vol_shift='+shift.toFixed(4));
      const ns=d.strategies&&d.strategies[0];
      if(mySeq!==seq || !ns || ns.error) return;  // stale or vanished
      renderSurface(plot, ns);
    }catch(e){ if(mySeq===seq) toast('Reprice failed: '+e.message); }
  }
  slider.oninput=()=>{
    const v=parseFloat(slider.value);
    read.textContent=fmt(v);
    clearTimeout(timer);
    timer=setTimeout(()=>reprice(v-vol0), 250);
  };
  btn.onclick=()=>{
    clearTimeout(timer); seq++;           // drop any in-flight reprice
    slider.value=vol0; read.textContent=fmt(vol0);
    renderSurface(plot, orig);
  };
  return row;
}

function renderSurface(el, st){
  const axis={ gridcolor:'#1e2836', zerolinecolor:'#1e2836', color:'#8b98a8',
    showbackground:true, backgroundcolor:'#0f141c' };
  const traces=[{
    type:'surface', x:st.dates, y:st.spots, z:st.values,
    // Diverging around $0 in the app's palette: credit red → neutral → debit green.
    colorscale:[[0,'#ef4444'],[0.5,'#2a3546'],[1,'#22c55e']], cmid:0,
    colorbar:{ tickprefix:'$', tickfont:{color:'#8b98a8', size:10},
      outlinewidth:0, len:.7, thickness:14 },
    contours:{ z:{ show:true, usecolormap:true, project:{z:true} } },
    hovertemplate:'%{x}<br>underlying $%{y:.2f}<br>value $%{z:.2f}<extra></extra>',
  }];
  // Yellow dot: the position right now (today's column, spot row nearest the
  // live underlying).
  let yi=0;
  st.spots.forEach((s,i)=>{ if(Math.abs(s-st.spot)<Math.abs(st.spots[yi]-st.spot)) yi=i; });
  traces.push({ type:'scatter3d', mode:'markers',
    x:[st.dates[0]], y:[st.spots[yi]], z:[st.values[yi][0]],
    marker:{size:5, color:'#eab308'}, showlegend:false,
    hovertemplate:'now · underlying $%{y:.2f} · $%{z:.2f}<extra></extra>' });
  // Dashed strike guides along the floor.
  const zmin=Math.min(...st.values.map(r=>Math.min(...r)));
  st.strikes.forEach(k=>{
    if(k<st.spots[0]||k>st.spots[st.spots.length-1]) return;
    traces.push({ type:'scatter3d', mode:'lines',
      x:st.dates, y:st.dates.map(()=>k), z:st.dates.map(()=>zmin),
      line:{color:'rgba(139,152,168,.65)', width:3, dash:'dash'},
      hoverinfo:'skip', showlegend:false });
  });
  // Plotly.react (not newPlot) + uirevision: repricing from the vol slider
  // swaps the data in place and keeps the user's camera angle.
  Plotly.react(el, traces, {
    paper_bgcolor:'transparent', font:{color:'#8b98a8', size:11},
    margin:{l:0,r:0,t:8,b:0}, showlegend:false, uirevision:'keep',
    scene:{ xaxis:{...axis, title:{text:'date'}},
            yaxis:{...axis, title:{text:'underlying ($)'}},
            zaxis:{...axis, title:{text:'net value ($)'}},
            camera:{eye:{x:1.7,y:-1.7,z:0.7}}, uirevision:'keep' },
  }, {displaylogo:false, responsive:true});
}
$('surface-refresh').onclick=()=>loadSurfaces();
