// Create/retry/race/delete behaviour of frontend/js/projects.js.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';

const src = fs.readFileSync(path.join(process.argv[2] || '.', 'frontend/js/projects.js'), 'utf8');
const make = new Function('fetch',src+'\nreturn ipcProjects();');
const calls=[];
let fail=true;
const ui=make(async (url, options)=>{
  const name=options.body.get('file').name;
  calls.push(name);
  if(name==='retry.txt' && fail) throw new Error('disconnected');
  return {ok:true};
});
let creates=0;
const files=['ok.txt','retry.txt'].map(name=>new File(['test'],name));
Object.assign(ui,{
  showNewProject:true, workspaceMode:'ctf',
  np:{title:'X',origin:'local',goal:'test',category:'misc',hints:[]},
  $refs:{npfile:{files}}, api:async()=>{creates++;return {project:{id:'p',category:'misc'}};},
  loadProjects:async()=>{},openProject:async id=>{ui.selectedId=id;},
});
await Promise.all([ui.createProject(),ui.createProject()]);
assert.equal(creates,1);
assert.match(ui.projectFormError,/retry.txt/);
assert.equal(ui.showNewProject,true);
fail=false;
await ui.createProject();
assert.deepEqual(calls,['ok.txt','retry.txt','retry.txt']);
assert.equal(creates,1);
assert.equal(ui.showNewProject,false);
assert.equal(ui.selectedId,'p');
for(const notModified of [false,true]){
  const replies=[];
  ui.api=(method,url,body,headers,meta)=>new Promise(resolve=>{
    replies.push((status,etag)=>{meta.etag=etag;resolve(status ? {project:{status}} : null);});
  });
  ui.current={project:{status:'completed'}};
  ui._detailEtag='new'; ui._detailEtagId='p';
  const a=ui.loadProject('p'), b=ui.loadProject('p');
  replies[1](notModified?null:'completed','new');
  await b;
  replies[0]('running','old');
  assert.equal(await a,false);
  assert.equal(ui.current.project.status,'completed');
  assert.equal(ui._detailEtag,'new');
}
globalThis.confirm=()=>true;
let alert='';
Object.assign(ui,{
  current:{project:{id:'p',title:'Project P'}},
  api:async()=>({cleanup_pending:true}), flash:msg=>{alert=msg;},
  stopEdgeFlow(){}, loadCompetitions:async()=>{}, pentestRequest:0,
});
await ui.deleteProject();
assert.match(alert,/cleanup pending/);
assert.equal(ui.selectedId,null);
console.log('project form checks passed');
