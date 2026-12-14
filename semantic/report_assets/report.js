// Offline only. Text, numbers, evidence and links already exist in the document.
// Drawing input contains only aggregate numbers, label text and outline studies.
(() => {
  "use strict";
  const data = JSON.parse(document.getElementById("art-data").textContent);
  const all = selector => Array.from(document.querySelectorAll(selector));
  const clamp = (x, min, max) => Math.min(max, Math.max(min, x));
  const ink = "#2b2926", linen = "#f2eee5";
  const pigments = data.paints;
  const checks = Object.values(data.checks);
  const seed = JSON.stringify([data.dims, data.score, pigments, checks.map(c => c.n)])
    .split("").reduce((s, ch) => Math.imul(s ^ ch.charCodeAt(0), 16777619) >>> 0, 2166136261);
  function generator(s) {
    return () => ((s = Math.imul(s, 1664525) + 1013904223 >>> 0) / 4294967296);
  }
  function tint(hex, offset) {
    const rgb = [1, 3, 5].map(i => clamp(parseInt(hex.slice(i, i + 2), 16) + offset, 0, 255));
    return "rgb(" + rgb.join(",") + ")";
  }

  // Paint uneven knife edges in pixel coordinates. A single brush scale on both axes.
  function paint(ctx, polygon, color, random, amount = 1) {
    const size = Math.min(ctx.canvas.width, ctx.canvas.height) / 340;
    const radius = clamp(size * amount, .25, 3);
    const gradient = ctx.createLinearGradient(0, 0, ctx.canvas.width, ctx.canvas.height * .6);
    gradient.addColorStop(0, tint(color, 6 * random()));
    gradient.addColorStop(1, tint(color, -7 * random()));
    ctx.fillStyle = gradient;
    ctx.beginPath();
    polygon.forEach(([x, y], i) => {
      const [u, v] = polygon[(i + 1) % polygon.length];
      const length = Math.hypot(u - x, v - y);
      const count = clamp(Math.ceil(length / (8 + 9 * size)), 2, 80);
      const phase = random() * Math.PI;
      for (let k = 0; k < count; k++) {
        const t = k / count;
        const w = radius * (Math.sin(Math.PI * t) * Math.cos(5 * t + phase) + random() * .45);
        ctx.lineTo(x * (1 - t) + u * t + w, y * (1 - t) + v * t - w);
      }
    });
    ctx.closePath();
    ctx.fill();
  }

  // Scan conversion counts only pigment still visible after overlap and clipping.
  function scan(points, width, height, used, reserve) {
    const ys = points.map(p => p[1]);
    const bottom = Math.min(height, Math.ceil(Math.max(...ys)));
    let area = 0;
    for (let y = Math.max(0, Math.floor(Math.min(...ys))); y < bottom; y++) {
      const hits = [];
      for (let i = 0; i < points.length; i++) {
        const a = points[i], b = points[(i + 1) % points.length];
        if ((a[1] > y + .5) !== (b[1] > y + .5)) {
          hits.push(a[0] + (b[0] - a[0]) * (y + .5 - a[1]) / (b[1] - a[1]));
        }
      }
      hits.sort((a, b) => a - b);
      for (let k = 0; k + 1 < hits.length; k += 2) {
        const from = Math.max(0, Math.ceil(hits[k] - .5));
        const to = Math.min(width, Math.ceil(hits[k + 1] - .5));
        for (let x = from; x < to; x++) {
          const at = width * y + x;
          if (!used[at]) area++;
          if (reserve) used[at] = 1;
        }
      }
    }
    return area;
  }

  // A plate stores individual brush outlines in local coordinates, never a bitmap.
  // Fit marks from the front backwards. Each color has its own area budget.
  function layout(name, aspect, random) {
    const score = name === "head" ? data.score : data.dims[name];
    if (!score) return [];
    const width = Math.round(180 * Math.sqrt(aspect));
    const height = Math.round(width / aspect);
    const area = width * height, scale = Math.sqrt(area);
    const used = new Uint8Array(area);
    const [angle, grouping, crop, economy, emphasis] =
      ["D1","D2","D3","D4","D5"].map(k => (data.dims[k] ?? 50) / 100);
    const tilt = (1 - angle) ** 1.7 * (random() > .5 ? 1 : -1) * 1.15;
    const layers = [];
    const palette = pigments.map(p => p.weight / 100 * clamp(score, 5, 96) * area);
    const seen = new Set();
    for (const plate of data.plates[name]) {
      const i = pigments.length === 1 ? 0 : plate.color;
      if (i >= pigments.length) continue;
      const echo = seen.has(i);
      seen.add(i);
      const field = !!plate.field;
      const x = field ? .5 : plate.at[0], y = field ? .5 : plate.at[1];
      const min = .26 * (1 - crop) ** 2;
      const scatter = 1.24 - .3 * grouping;
      const place = z => clamp(.5 + (z - .5) * scatter + (random() - .5) * .09, min, 1 - min);
      const main = {i, field, x: place(x), y: place(y), edges: plate.edges,
        a: tilt * (field ? 1 : .52) + (random() - .5) * (1 - angle) * .42,
        share: echo ? .88 - .7 * emphasis : 1};
      layers.push(main);
    }
    // Low-density and monochrome compositions still have their own silhouettes.
    const accents = Math.round((1 - economy) ** 2 * Math.min(10, score / 4));
    for (let n = 0; n < accents; n++) {
      const basis = layers[n % layers.length];
      const i = n % pigments.length;
      if (palette[i] < .05 * area || basis.field) continue;
      layers.push({...basis, i, x: .12 + .76 * random(), y: .14 + .72 * random(),
        a: basis.a + random() * .5, share: .24 - emphasis * .17});
    }
    const mass = palette.map((_, i) => layers.reduce((t, p) => t + (p.i === i ? p.share : 0), 0));
    let remaining = area;
    const result = [];
    for (const mark of layers.reverse()) {
      const target = Math.min(remaining, palette[mark.i] * mark.share / mass[mark.i]);
      const cos = Math.cos(mark.a), sin = Math.sin(mark.a);
      // Project an outline with one scalar for both coordinates. Recompute only
      // the horizon's extent when the view changes from portrait to landscape.
      function polygon(size) {
        if (mark.field) {
          const baseline = height * (1.05 - size);
          const slope = Math.tan(mark.a) * width;
          return [[0, baseline - slope * .5], [width * .43, baseline - .07 * slope + height * .012],
            [width, baseline + slope * .5], [width, 4 * height], [0, 4 * height]];
        }
        return mark.edges.map(([dx,dy]) => [
          mark.x * width + (dx * cos - dy * sin) * scale * size,
          mark.y * height + (dx * sin + dy * cos) * scale * size
        ]);
      }
      if (target < 2) continue;
      let lo = mark.field ? -5 : 0, hi = mark.field ? 6 : 1;
      while (hi < 64 && scan(polygon(hi),width,height,used,false) < target) hi *= 2;
      for (let j = 0; j < 14; j++) {
        const mid = (lo + hi) / 2;
        if (scan(polygon(mid),width,height,used,false) < target) lo = mid; else hi = mid;
      }
      const pts = polygon((lo + hi) / 2);
      const visible = scan(pts,width,height,used,true);
      palette[mark.i] -= visible;
      mass[mark.i] -= mark.share;
      remaining -= visible;
      result.push({points: pts.map(([x,y]) => [x / width, y / height]),
        color: tintValue(pigments[mark.i].hex, mark.share < 1 ? 12 : 0)});
    }
    return result.reverse();
  }
  function tintValue(hex, delta) {
    return "#" + [1,3,5].map(i => Math.min(255,parseInt(hex.slice(i,i+2),16)+delta)
      .toString(16).padStart(2,"0")).join("");
  }
  function headingInk(ctx, img) {
    const box = img.getBoundingClientRect();
    for (const css of [".wordmark",".when"]) {
      const el = document.querySelector(css);
      const r = el.getBoundingClientRect(), x = ctx.canvas.width / box.width;
      const pixels = ctx.getImageData((r.left - box.left) * x, (r.top - box.top) * x,
        Math.max(1,r.width*x),Math.max(1,r.height*x)).data;
      let light = 0, dark = 0;
      for(let i=0; i<pixels.length; i+=16) {
        if(pixels[i]*.299 + pixels[i+1]*.587 + pixels[i+2]*.114 > 147) light++; else dark++;
      }
      el.style.color = light >= dark ? "#151412" : "#fffdfa";
      el.classList.toggle("mixed", Math.min(light,dark) > .04 * (light+dark));
    }
  }

  const ratios = {
    head: w => w <= 510 ? 920/646 : w <= 900 ? 1500/870 : 1.875,
    D1: w => w <= 525 ? 900/470 : w <= 799 ? 1360/532 : 1980/555,
    D2: w => w < 370 ? 690/512 : 930/560, D3: w => w < 370 ? 690/512 : 930/560,
    D4: w => w <= 305 ? 690/660 : 895/1024,
    D5: w => w <= 525 ? 900/470 : w <= 799 ? 1360/622 : 1550/575,
    month: w => w <= 615 ? 920/358 : 1800/440,
    mat: w => w <= 520 ? 920/50 : 1800/64, roll: w => w <= 520 ? 920/304 : 1800/320
  };
  let monthMode = document.querySelector('[data-mode="actions"]') ? "actions" : "month";
  function draw(img) {
    const key = img.dataset.base, w = img.clientWidth || (img.dataset.drawn ? 0 : 540);
    if (!w) return;
    const aspect = ratios[key] ? ratios[key](w) : 520/150;
    const width = Math.min(2048, Math.ceil(w * Math.min(2,window.devicePixelRatio||1)));
    const height = Math.max(1, Math.round(width / aspect));
    const signature = width + "/" + (key === "month" ? monthMode : key);
    if (signature === img.dataset.drawn) return;
    const canvas = document.createElement("canvas");
    canvas.width = width; canvas.height = height;
    const ctx = canvas.getContext("2d",{willReadFrequently:true});
    const random = generator(seed + key.charCodeAt(1));
    const plate = data.plates[key];
    const accent = !ratios[key];
    function box(left,top,right,bottom,color) {
      if(right<=left || bottom<=top) return;
      paint(ctx, [[left,top],[right,top],[right,bottom],[left,bottom]], color, random,.75);
    }
    if (!accent) box(-2,-2,width+2,height+2,linen);
    if (plate) {
      for (const p of layout(key,width/height,random))
        paint(ctx,p.points.map(([x,y])=>[x*width,y*height]),p.color,random,1.65);
      // The fine grain breaks up solid fields without changing their outline.
      const pixels = ctx.getImageData(0,0,width,height);
      const weave = Array.from({length:127}, () => random()*3-1.5);
      for(let i=0;i<pixels.data.length;i+=4){
        const x = (i >> 2) % width, y = Math.floor((i >> 2) / width);
        const v = random()*4-2 + weave[x % 89] + weave[y % 127];
        for(let j=0;j<3;j++)pixels.data[i+j]+=v;
      }
      ctx.putImageData(pixels,0,0);
    } else if (key==="month") {
      const vals=data.months.map(m=>monthMode==="actions"?pigments.map(p=>m.materials[p.key]):
        [m.sampled,m.sessions-m.sampled]);
      const colors=monthMode==="actions"?pigments.map(p=>p.hex):["#373530","#bab2a4"];
      const max=Math.max(1,...vals.map(row=>row.reduce((a,b)=>a+b,0)));
      const col=width/vals.length, gap=Math.min(col*.05,width*.01);
      vals.forEach((row,j)=>{
        let bottom=height-3;
        row.forEach((v,i)=>{
          const upper=bottom-(height-10)*v/max;
          box(col*j+gap,upper,col*(j+1)-gap,bottom,colors[i]);
          bottom=upper;
        });
      });
    } else if (key==="mat") {
      let left=0;
      for(const p of pigments){box(left,0,left+width*p.weight,height,p.hex);left+=width*p.weight}
    } else if (key==="roll") {
      const total=checks.reduce((s,c)=>s+c.n,0);
      let x=0;
      for(const c of checks){
        const size=width*c.n/total;
        let y=height;
        for (const [field,color] of [["strong",ink],["basic","#9a958c"],["fail","#d6d0c5"]]){
          const next=y-height*c[field]/c.n;
          box(x+1,next,x+size-1,y,color);
          y=next;
        }
        x+=size;
      }
    } else {
      const index=["mark","edit","replace","items","method"].indexOf(key);
      const pair=[[0,1],[2,0],[3,2],[1,2],[0,3]][index];
      if (!pair) return;
      const cut=(p,i)=>paint(ctx,p.map(([x,y])=>[x*width,y*height]),pigments[pair[i]%pigments.length].hex,random);
      const skew=(index%3)*.08;
      cut([[.01,.43],[.35,.31+skew],[.92,.10+skew],[1,.36],[.4,.56],[0,.75]],0);
      cut([[.11,.93],[.5,.58],[.96,.48],[.85,.68],[.26,.87]],1);
    }
    img.width=width;img.height=height;
    img.src=canvas.toDataURL(accent?"image/png":"image/jpeg",.94);
    img.dataset.drawn=signature;
    if(key==="head")headingInk(ctx,img);
  }
  for(const table of all(".table-scroll table")){
    const cols=Array.from(table.tHead.rows[0].cells,cell=>cell.textContent);
    for(const row of table.tBodies[0].rows){
      Array.from(row.cells).forEach((cell,i)=>cell.dataset.field=cols[i]);
    }
  }
  const images=all("img[data-base]");
  let scheduled=false;
  function refresh() {
    if (scheduled) return;
    scheduled=true;
    setTimeout(()=>{
      scheduled=false;
      for(const img of images)draw(img);
    },0);
  }
  if(window.ResizeObserver){
    const observer=new ResizeObserver(refresh);
    images.forEach(img=>observer.observe(img));
  }
  window.addEventListener("resize",refresh);
  for(const panel of all("details")) panel.addEventListener("toggle",refresh);
  // Direct navigation and a keyboard-accessible selector for local examples.
  const buttons=all("[data-turn]");
  buttons.forEach((btn,i)=>{
    btn.onclick=()=>{
      buttons.forEach((other,j)=>{
        other.setAttribute("aria-pressed",String(i===j));
        document.getElementById("story-"+j).hidden=i!==j;
      });
      refresh();
    };
    btn.onkeydown=e=>{
      if(!["ArrowRight","ArrowLeft"].includes(e.key))return;
      const next=buttons[(i+(e.key==="ArrowRight"?1:-1)+buttons.length)%buttons.length];
      next.focus();next.click();
    };
  });
  for(const a of all("[data-scene]"))a.onclick=()=>buttons[Number(a.dataset.scene)].click();
  const menu=all("nav div a");
  function highlight(){
    const visible=menu.filter(a=>document.querySelector(a.hash).getBoundingClientRect().top<innerHeight*.37);
    for(const a of menu)a.setAttribute("aria-current",String(a===visible[visible.length-1]));
  }
  window.addEventListener("scroll",highlight,{passive:true});
  function buttonsFor(selector,display,start=0){
    const controls=all(selector);
    function set(i){
      controls.forEach((el,j)=>el.setAttribute("aria-pressed",String(i===j)));
      display(i);
    }
    controls.forEach((el,i)=>{el.onclick=el.onfocus=el.onmouseenter=()=>set(i)});
    if(controls.length)set(start);
  }
  const months=all("[data-month]");
  if(months.length){
    let active=0;
    const cross=data.months[0].month.slice(0,4)!==data.months[data.months.length-1].month.slice(0,4);
    const labels=all(".months span");
    const label=m=>cross?m.month:Number(m.month.slice(-2))+" 月";
    function display(i){
      active=i;
      const m=data.months[i];
      const el=document.getElementById("month-summary");
      const strong=document.createElement("strong");
      strong.textContent=label(m);
      el.replaceChildren(strong);
      if(monthMode==="month"){
        el.append(m.sessions+" 场对话　切分 "+m.sampled+" 场"+(m.turns==null?"":"　发言 "+m.turns.toLocaleString("en-US")+" 次"));
      }else for(const p of pigments){
        const span=document.createElement("span"), dot=document.createElement("i");
        span.className="mat-item";dot.style.background=p.hex;
        span.append(dot,p.shortZh+" "+m.materials[p.key]);el.append(span);
      }
      labels.forEach((l,j)=>l.classList.toggle("sel",i===j));
    }
    buttonsFor("[data-month]",display,data.months.reduce((n,m,i)=>m.sessions>data.months[n].sessions?i:n,0));
    function mode(next){
      monthMode=next;
      document.getElementById("mlegend").hidden=next==="actions";
      for(const b of all("[data-mode]"))b.setAttribute("aria-pressed",String(b.dataset.mode===next));
      const pic=document.querySelector(".wash img");
      pic.alt=next==="actions"?"各月修改不同种类材料的会话次数":"每月总会话数和选入评测的会话数";
      months.forEach((b,i)=>{
        const m=data.months[i];
        b.setAttribute("aria-label",label(m)+"，"+(next==="actions"?pigments.map(p=>p.zh+" "+m.materials[p.key]+" 场").join("，"):
          m.sessions+" 场会话，完成切分 "+m.sampled+" 场"));
      });
      display(active);draw(pic);
    }
    for(const b of all("[data-mode]"))b.onclick=()=>mode(b.dataset.mode);
    mode(monthMode);
  }
  buttonsFor("[data-check]",i=>{
    const code=Object.keys(data.checks)[i],c=data.checks[code];
    const link=document.createElement("a");
    link.href="#"+code.slice(0,2);link.textContent=c.title+" ↑";
    document.getElementById("readout").replaceChildren(link,
      c.n+" 次　高阶 "+c.strong+"　基础 "+c.basic+"　未达要求 "+c.fail);
  });
  for(const img of images) draw(img);
  document.fonts.ready.then(refresh);
  highlight();
})();
