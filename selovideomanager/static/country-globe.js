(() => {
  const panel = document.getElementById("country-globe");
  if (!panel) return;
  const canvas = panel.querySelector("canvas");
  const ctx = canvas.getContext("2d");
  const list = panel.querySelector(".cg-list");
  const status = panel.querySelector(".cg-status");
  const total = panel.querySelector(".cg-total");
  if (!ctx) { status.textContent = "Tarayıcı küreyi desteklemiyor."; return; }
  let geo, countries = [], centerLon = 15, centerLat = 30, width = 0, height = 0;
  let dragging = null, frame = 0, busy = false;
  const rad = Math.PI / 180;
  const wrap = lon => ((lon + 180) % 360 + 360) % 360 - 180;
  function project(lon, lat) {
    const l = wrap(lon - centerLon) * rad, p = lat * rad, c = centerLat * rad;
    return [Math.cos(p) * Math.sin(l),
      Math.cos(c) * Math.sin(p) - Math.sin(c) * Math.cos(p) * Math.cos(l),
      Math.sin(c) * Math.sin(p) + Math.cos(c) * Math.cos(p) * Math.cos(l)];
  }
  function draw() {
    frame = 0;
    if (!width || !height) return;
    ctx.clearRect(0, 0, width, height);
    const x = width / 2, y = height / 2, r = Math.min(width, height) * .405;
    const glow = ctx.createRadialGradient(x, y, r * .8, x, y, r * 1.24);
    glow.addColorStop(0, "rgba(25,149,207,0)");
    glow.addColorStop(.55, "rgba(35,170,237,.25)");
    glow.addColorStop(1, "rgba(35,170,237,0)");
    ctx.fillStyle = glow; ctx.fillRect(x-r*1.25, y-r*1.25, r*2.5, r*2.5);
    ctx.save(); ctx.beginPath(); ctx.arc(x,y,r,0,Math.PI*2); ctx.clip();
    const sphere = ctx.createRadialGradient(x-r*.4,y-r*.5,r*.05,x+r*.25,y+r*.25,r*1.55);
    sphere.addColorStop(0,"#17445f"); sphere.addColorStop(.65,"#102d48"); sphere.addColorStop(1,"#08182b");
    ctx.fillStyle = sphere; ctx.fillRect(x-r,y-r,2*r,2*r);
    function line(coords) {
      ctx.beginPath(); let drawing = false;
      for (const [lon,lat] of coords) {
        const [px,py,z] = project(lon,lat);
        if (z < 0) { drawing = false; continue; }
        if (!drawing) { ctx.moveTo(x+px*r,y-py*r); drawing = true; }
        else ctx.lineTo(x+px*r,y-py*r);
      }
      ctx.stroke();
    }
    ctx.lineWidth = .65; ctx.strokeStyle = "rgba(121,188,219,.18)";
    for (let lat=-60;lat<=60;lat+=30) line(Array.from({length:181},(_,i)=>[-180+i*2,lat]));
    for (let lon=-180;lon<180;lon+=30) line(Array.from({length:91},(_,i)=>[lon,-90+i*2]));
    if (geo) {
      for (const [lon,lat] of geo.dots) {
        const [px,py,z] = project(lon,lat);
        if (z < .015) continue;
        ctx.fillStyle = "rgba(108,210,226," + (.30 + .55*z).toFixed(2) + ")";
        const size = Math.max(.65, r * .0075);
        ctx.beginPath(); ctx.arc(x+px*r,y-py*r,size*(.55+.45*z),0,Math.PI*2); ctx.fill();
      }
      const points = countries.filter(c=>geo.countries[c.code]).map(c=>({...c, pos:geo.countries[c.code]}));
      if (points.length > 1) {
        const a = points[0].pos;
        ctx.strokeStyle="rgba(88,220,248,.58)"; ctx.lineWidth=1.2;
        for (const b of points.slice(1,25)) {
          const dl=wrap(b.pos[0]-a[0]);
          line(Array.from({length:41},(_,i)=>[a[0]+dl*i/40,a[1]+(b.pos[1]-a[1])*i/40]));
        }
      }
      for (const c of points) {
        const [px,py,z]=project(c.pos[0],c.pos[1]);
        if (z < 0) continue;
        const xx=x+px*r, yy=y-py*r, size=Math.min(8,3+Math.log2(c.count+1));
        const halo=ctx.createRadialGradient(xx,yy,0,xx,yy,size*3);
        halo.addColorStop(0,"rgba(255,215,105,.85)"); halo.addColorStop(1,"rgba(255,181,70,0)");
        ctx.fillStyle=halo; ctx.beginPath(); ctx.arc(xx,yy,size*3,0,Math.PI*2); ctx.fill();
        ctx.fillStyle="#ffcf67"; ctx.beginPath(); ctx.arc(xx,yy,size/1.5,0,Math.PI*2); ctx.fill();
      }
    }
    ctx.restore(); ctx.strokeStyle="rgba(125,215,244,.65)"; ctx.lineWidth=1;
    ctx.beginPath(); ctx.arc(x,y,r,0,Math.PI*2); ctx.stroke();
  }
  function repaint() { if (!frame) frame=requestAnimationFrame(draw); }
  function resize() {
    const box=canvas.getBoundingClientRect(), dpr=Math.min(window.devicePixelRatio || 1,2);
    width=box.width; height=box.height;
    if (!width || !height) return;
    canvas.width=Math.round(width*dpr); canvas.height=Math.round(height*dpr);
    ctx.setTransform(dpr,0,0,dpr,0,0); repaint();
  }
  canvas.addEventListener("pointerdown",e=>{
    dragging=[e.clientX,e.clientY]; canvas.setPointerCapture(e.pointerId);
  });
  canvas.addEventListener("pointermove",e=>{
    if (!dragging) return;
    centerLon=wrap(centerLon-(e.clientX-dragging[0])*.45);
    centerLat=Math.max(-80,Math.min(80,centerLat+(e.clientY-dragging[1])*.35));
    dragging=[e.clientX,e.clientY]; repaint();
  });
  for (const event of ["pointerup","pointercancel","lostpointercapture"])
    canvas.addEventListener(event,()=>{dragging=null;});
  canvas.addEventListener("keydown",e=>{
    if (!["ArrowLeft","ArrowRight","ArrowUp","ArrowDown"].includes(e.key)) return;
    e.preventDefault();
    centerLon=wrap(centerLon+(e.key==="ArrowLeft"?-12:e.key==="ArrowRight"?12:0));
    centerLat=Math.max(-80,Math.min(80,centerLat+(e.key==="ArrowUp"?12:e.key==="ArrowDown"?-12:0)));
    repaint();
  });
  panel.querySelector(".cg-reset").addEventListener("click",()=>{centerLon=15;centerLat=30;repaint();});
  function renderList(data) {
    list.replaceChildren();
    for (const c of countries) {
      const row=document.createElement("button"); row.type="button"; row.className="cg-country";
      const flag=document.createElement("span"); flag.className="cg-flag";
      flag.textContent=[...c.code].map(ch=>String.fromCodePoint(127397+ch.charCodeAt(0))).join("");
      const name=document.createElement("span"); name.textContent=geo?.countries[c.code]?.[2] || c.name;
      const count=document.createElement("strong"); count.textContent=c.count;
      row.append(flag,name,count);
      row.addEventListener("click",()=>{
        const pos=geo?.countries[c.code]; if (!pos) return;
        centerLon=pos[0]; centerLat=pos[1]; repaint();
      });
      list.append(row);
    }
    if (!countries.length) {
      const empty=document.createElement("p"); empty.textContent="Şu anda ülke bilgisi bulunan bağlantı yok."; list.append(empty);
    }
    total.textContent=String(data.total || 0);
    status.textContent=(data.unknown ? data.unknown + " bağlantının ülkesi henüz bilinmiyor. " : "") +
      "Son güncelleme " + new Date(data.updated_at).toLocaleTimeString("tr-TR");
  }
  async function refresh() {
    if (busy || document.hidden) return;
    busy=true;
    try {
      const response=await fetch(panel.dataset.countries,{cache:"no-store"});
      if (!response.ok) throw new Error("status");
      const data=await response.json();
      countries=Array.isArray(data.countries)?data.countries:[];
      renderList(data); repaint();
    } catch { status.textContent="Ülke bilgileri şu anda alınamıyor."; }
    finally { busy=false; }
  }
  fetch(panel.dataset.geometry).then(r=>{if(!r.ok)throw Error();return r.json();})
    .then(data=>{geo=data;repaint();}).catch(()=>{status.textContent="Harita yüklenemedi.";});
  new ResizeObserver(resize).observe(canvas);
  resize(); refresh();
  setInterval(refresh,30000);
  document.addEventListener("visibilitychange",()=>{if(!document.hidden)refresh();});
})();
