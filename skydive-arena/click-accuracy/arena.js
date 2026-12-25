'use strict';
const stage = document.querySelector('section');
const demo = location.hash !== '#run';
const next = document.querySelector('#next');
const marks = document.querySelector('#marks');
const statusLine = document.querySelector('output');
let target, events, passed, serial = 0, start;
next.hidden = !demo;

function random(seed) {
  return () => ((seed = (Math.imul(1664525, seed) + 1013904223) >>> 0) / 4294967296);
}
function rect(node) {
  const {x,y,width,height} = node.getBoundingClientRect();
  return [x,y,width,height];
}
function calibrate() {
  marks.hidden = false;
  marks.replaceChildren();
  return [[10,12],[90,12],[50,50],[10,88],[90,88]].map(([x,y]) => {
    const el = marks.appendChild(document.createElement('i'));
    Object.assign(el.style,{left:x+'%',top:y+'%'});
    const [l,t,w,h] = rect(el);
    return [l+w/2,t+h/2];
  });
}
function shapes(level, rand) {
  const palette = [['红色','#df3838'],['蓝色','#2570de'],['绿色','#008665'],['紫色','#8b49d5']];
  const index = Math.floor(rand()*4), circle = rand() > .5;
  const cols = [3,4,6,7,13][level-1], rows = [2,3,4,5,9][level-1];
  const n = level===1 ? 1 : cols*rows;
  const wanted = Math.floor(rand()*n);
  const size = Math.min([84,52,22,18,13][level-1],stage.clientHeight/rows-4,stage.clientWidth/cols-4);
  for(let i=0;i<n;i++){
    const b = stage.appendChild(document.createElement('button'));
    const color = i===wanted ? index : (index+1+Math.floor(rand()*3))%4;
    const round = i===wanted ? circle : rand()>.5;
    let x=((i%cols)+.25+rand()*.5)/cols*stage.clientWidth;
    let y=(Math.floor(i/cols)+.25+rand()*.5)/rows*stage.clientHeight;
    if(level===4 && i===wanted) x = x<stage.clientWidth/2 ? size/2+3 : stage.clientWidth-size/2-3;
    b.className='shape';
    Object.assign(b.style,{left:x+'px',top:y+'px',width:size+'px',height:size+'px',
      background:palette[color][1],borderRadius:round?'50%':'0'});
    if(i===wanted) target=b;
  }
  return ['点击'+palette[index][0]+(circle?'圆形':'正方形'),circle?'circle':'rect'];
}
function gui(level, rand) {
  const pick = a => a[Math.floor(rand()*a.length)];
  let label, html;
  const titles = ['保存更改','系统设置','编辑文档','文件资源管理器','工作表'];
  const buttons = a => a.map(x=>'<button>'+x+'</button>').join('');
  if(level===1){
    const a=['保存','不保存','取消'];
    label=pick(a);
    html='<p>是否保存对「项目说明」所做的更改？</p><nav>'+buttons(a)+'</nav>';
  }else if(level===2){
    const a=['夜间模式','自动调整亮度','显示通知','省电模式','自动同步'];
    label=pick(a);
    html=a.map(x=>'<div class="row">'+x+'<button title="'+x+'">●</button></div>').join('');
  }else if(level===3){
    const a=['↶','↷','✂','＋','−','★','⚙','⌕','☰'];
    label=pick(a);
    html='<div class="tools">'+buttons(a)+'</div><p>文档草稿</p><p>选择工具栏中的操作来编辑文档。</p>';
  }else if(level===4){
    const a=Array.from({length:7},(_,i)=>'季度报告_'+String(1+i+Math.floor(rand()*8)*10).padStart(2,'0')+'.pdf');
    label=pick(a);
    html='<div class="files">'+buttons(a)+'</div>';
  }else{
    label=pick('ABCDEFGH')+pick('12345678');
    html='<table><tr><th></th>'+[...'ABCDEFGH'].map(c=>'<th>'+c+'</th>').join('')+'</tr>'+
      [...'12345678'].map(r=>'<tr><th>'+r+'</th>'+[...'ABCDEFGH'].map(c=>
        '<td><button title="'+c+r+'">'+Math.floor(rand()*100)+'</button></td>').join('')+'</tr>').join('')+'</table>';
  }
  stage.innerHTML='<div class="window"><h3>'+titles[level-1]+'</h3>'+html+'</div>';
  const panel=stage.firstChild;
  panel.style.left=50+(rand()-.5)*Math.min(35,90-panel.offsetWidth/stage.clientWidth*100)+'%';
  panel.style.top=50+(rand()-.5)*Math.min(30,90-panel.offsetHeight/stage.clientHeight*100)+'%';
  target=[...stage.querySelectorAll('button')].find(b=>(b.title||b.textContent)===label);
  return ['点击'+['按钮','设置开关','工具栏图标','文件','单元格'][level-1]+'「'+label+'」','rect'];
}
function show({kind,level,seed,id}) {
  marks.hidden=true;
  stage.replaceChildren();
  events=[]; passed=false; statusLine.textContent='';
  stage.className=kind==='geo'?'art':'';
  document.querySelector('header span').textContent=(kind==='geo'?'几何定位':'界面定位')+'   /   L'+level;
  if(!demo) document.querySelector('footer b').textContent=id?'# '+id.split('/').pop():'';
  const [instruction,shape]=(kind==='geo'?shapes:gui)(level,random(seed));
  start=performance.now();
  const [x,y,w,h]=rect(target);
  if(document.elementFromPoint(x+w/2,y+h/2)!==target || x<0 || y<0 || x+w>innerWidth || y+h>innerHeight)
    throw Error('Target clipped');
  return {instruction,shape,box:[x,y,w,h],stage:rect(stage)};
}
for(const type of ['pointerdown','pointerup','click']){
  document.addEventListener(type,e=>{
    if(!events || !marks.hidden) return;
    const button=e.target.closest('section button');
    if(type==='click' && button){
      button.setAttribute('aria-pressed','true');
      passed=target.getAttribute('aria-pressed')==='true';
      if(demo) statusLine.textContent=passed?'命中':'请重试';
    }
    events.push({type,x:e.clientX,y:e.clientY,ms:performance.now()-start,hit:e.target===target,passed});
  });
}
window.arena={show,calibrate,read:()=>({events,passed}),env:()=>[innerWidth,innerHeight,devicePixelRatio]};
function openCase(i){
  serial=(i+10)%10;
  const data=show({kind:serial%2?'gui':'geo',level:1+Math.floor(serial/2),seed:Math.imul(serial+1,2654435761)});
  document.querySelector('#brief h1').textContent=data.instruction;
  document.querySelector('#brief small').textContent='练习　'+String(serial+1).padStart(2,'0')+' / 10';
  next.textContent=serial===9?'首题 ↗':'下一题　→';
  refresh();
}
const completed=new Set();
function refresh(){
  document.querySelector('footer b').textContent='已完成 '+completed.size+' / 10';
  document.querySelectorAll('#steps button').forEach((b,i)=>{
    b.classList.toggle('done',completed.has(i));
    b.setAttribute('aria-current',String(serial===i));
  });
}
if(demo){
  document.querySelector('#reset').hidden=false;
  for(let i=0;i<10;i++){
    const step=document.createElement('button');
    step.textContent=String(i+1).padStart(2,'0');
    step.title=['单个靶标','保存弹窗','颜色与形状','系统设置','精细定位','工具栏','边缘目标','文件列表','密集靶标','工作表'][i];
    step.onclick=()=>openCase(i);
    document.querySelector('#steps').append(step);
  }
  next.onclick=()=>openCase(serial+1);
  document.querySelector('#reset').onclick=()=>{completed.clear();openCase(0)};
  stage.addEventListener('click',e=>{
    if(e.target===target){completed.add(serial);refresh()}
    else if(!e.target.closest('button'))statusLine.textContent='未命中';
  });
  window.addEventListener('resize',()=>openCase(serial));
  openCase(0);
}
