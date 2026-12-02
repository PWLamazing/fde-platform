'use strict';
const $=id=>document.getElementById(id);
const labels={new:'新建',ready:'就绪',simulating:'模拟运行',review:'人工检查',cancelled:'已取消',frozen:'已冻结'};
const actions={create:'创建任务',prepare:'设为就绪',simulate:'开始模拟',finish_simulation:'模拟完成',cancel:'取消任务',freeze:'冻结任务',resume:'恢复就绪'};
let me=null,current=null,createKey=null;
function node(tag,text,cls){const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n;}
function notify(text,error=false){$('message').hidden=false;$('message').textContent=text;$('message').className=error?'error':'';}
function stamp(x){return new Date(x).toLocaleString('zh-CN',{hour12:false});}
async function api(path,body){const opts={credentials:'same-origin',headers:{}};if(body!==undefined){opts.method='POST';opts.headers={'Content-Type':'application/json','X-CSRF-Token':me?.csrf||''};opts.body=JSON.stringify(body);}const r=await fetch(path,opts);const data=await r.json();if(!r.ok){const error=new Error(typeof data.detail==='string'?data.detail:'操作失败，请检查输入');error.status=r.status;throw error;}return data;}
let activeProject=null, visibleProjects=[], projectView=0;
const projectUrl=(suffix,id=activeProject.id)=>'/api/projects/'+id+suffix;
const projectLevel=()=>activeProject?.level||0;
function showProject(project){
    projectView++;
    activeProject=project;
    current=null;
    createKey=null;
    $('submit-create').disabled=false;
    $('task-list').replaceChildren();
    $('task-count').textContent='—';
    $('project-label').textContent=project.label+' · '+project.path;
    $('config-project-path').textContent=project.path;
    $('identity').textContent=me.username+' · '+(project.level>=40?'项目维护者':project.level>=30?'项目开发者':'项目查看者');
    $('new-btn').hidden=me.read_only||project.level<30;
    $('freeze-btn').hidden=me.read_only||project.id!==1||project.level<40;
    $('audit-btn').hidden=project.level<40;
    $('audit-panel').hidden=true;
    $('detail').replaceChildren(node('p','选择一项任务，查看当前项目的处理记录。','empty-detail'));
    $('config-dialog').close();
    $('create-dialog').close();
}
$('project-picker').onchange=async()=>{
    const project=visibleProjects.find(item=>item.id===Number($('project-picker').value));
    if(!project)return;
    showProject(project);
    const view=projectView;
    try{await loadTasks();}catch(error){if(view===projectView)notify(error.message,true);}
};
async function load(){
    try{
        me=await api('/api/me');
        visibleProjects=await api('/api/projects');
        if(!visibleProjects.length)throw new Error('当前没有可见项目');
        const selected=visibleProjects.find(item=>item.id===activeProject?.id)||visibleProjects[0];
        $('project-picker').replaceChildren();
        for(const project of visibleProjects){
            const option=node('option',project.label);
            option.value=project.id;
            $('project-picker').append(option);
        }
        $('project-picker').value=selected.id;
        showProject(selected);
        $('login-panel').hidden=true;
        $('workspace').hidden=false;
        $('logout').hidden=false;
        $('freeze-btn').textContent=me.control.frozen?'解除写入冻结':'冻结写入';
        $('freeze-banner').hidden=!me.control.frozen;
        $('freeze-banner').textContent='写入已冻结 · '+me.control.reason+'。任务仍可查看。';
        await loadTasks();
    }catch(error){
        if(error.status===401){
            me=null;
            activeProject=null;
            $('workspace').hidden=true;
            $('login-panel').hidden=false;
            $('logout').hidden=true;
            $('identity').textContent='';
        }else notify(error.message,true);
    }
}
async function loadTasks(){
    const view=projectView;
    const tasks=await api(projectUrl('/tasks'));
    if(view!==projectView)return;
    $('task-count').textContent=tasks.length+' 项';
    $('task-list').replaceChildren();
    if(!tasks.length){
        $('task-list').append(node('div','当前项目还没有任务。','empty-list'));
        return;
    }
    for(const task of tasks){
        const row=node('button',undefined,'task-row'+(current===task.id?' selected':''));
        row.type='button';
        row.append(node('h3',task.title));
        const meta=node('div',undefined,'task-meta');
        meta.append(node('span',labels[task.state],'badge '+task.state),node('span',task.creator_name+' · '+stamp(task.created_at)));
        row.append(meta);
        row.onclick=()=>{if(view===projectView)return select(task.id);};
        $('task-list').append(row);
    }
}
async function select(id){try{current=id;const data=await api('/api/tasks/'+id),t=data.task;if(current!==id||activeProject?.id!==t.project_id)return;$('detail').replaceChildren(node('p','任务 / '+t.id.slice(0,8),'eyebrow'),node('h2',t.title),node('span',labels[t.state],'badge '+t.state),node('p',t.description||'暂无补充描述','description'));const facts=node('dl',undefined,'facts');for(const [a,b]of [['来源','后台预览 · 人工试验'],['版本','v'+t.version],['代码基线',t.base_sha],['执行批次',t.execution_id||'未开始'],['动作范围','模拟执行，外部自动操作关闭']])facts.append(node('dt',a),node('dd',b));$('detail').append(facts);const buttons=node('div',undefined,'detail-actions');const next={new:['prepare','freeze','cancel'],ready:['simulate','freeze','cancel'],simulating:['finish_simulation','freeze','cancel'],review:['freeze','cancel'],frozen:['resume','cancel'],cancelled:[]}[t.state];for(const action of next){if(me.read_only)continue;if(t.source?.startsWith('feishu-')&&!['cancel','freeze'].includes(action))continue;if(projectLevel()<40&&(action!=='cancel'||me.id!==t.creator_id||projectLevel()<30))continue;const b=node('button',actions[action]);b.onclick=async()=>{b.disabled=true;try{await api('/api/tasks/'+id+'/events',{action,expected_version:t.version,event_key:crypto.randomUUID(),execution_id:action==='finish_simulation'?t.execution_id:null});await select(id);}catch(e){notify(e.message,true);}finally{b.disabled=false;}};buttons.append(b);}$('detail').append(buttons);const timeline=node('div',undefined,'timeline');timeline.append(node('h3','处理时间线'));for(const e of data.events){const n=node('div',undefined,'event');n.append(node('div',actions[e.action]||e.action,'event-title'),node('div',e.actor_name+' · '+stamp(e.created_at)+' · v'+e.version,'event-meta'));timeline.append(n);}$('detail').append(timeline,snapshotFacts(t));await renderEvidence(data);await loadTasks();}catch(e){notify(e.message,true);}}
$('new-btn').onclick=async()=>{
    const view=projectView;
    try{
        const revision=await api(projectUrl('/config'));
        if(view!==projectView)return;
        if(!revision.config.enabled)throw new Error('项目模拟已停用，请联系项目维护者');
        $('task-module').replaceChildren();
        for(const module of revision.config.modules){
            const option=node('option',module.name);
            option.value=module.key;
            $('task-module').append(option);
        }
        createKey=crypto.randomUUID();
        $('create-dialog').showModal();
    }catch(error){if(view===projectView)notify(error.message,true);}
};
$('close-dialog').onclick=()=>$('create-dialog').close();
$('create-form').onsubmit=async event=>{
    event.preventDefault();
    if(!createKey)return;
    const view=projectView;
    const button=$('submit-create');
    button.disabled=true;
    try{
        const data=new FormData(event.target);
        const task=await api(projectUrl('/tasks'),{title:data.get('title'),description:data.get('description'),
            module_key:data.get('module_key'),request_key:createKey});
        if(view!==projectView)return;
        $('create-dialog').close();
        event.target.reset();
        await select(task.id);
    }catch(error){if(view===projectView)notify(error.message,true);}
    finally{if(view===projectView)button.disabled=false;}
};
$('refresh').onclick=()=>load().catch(e=>notify(e.message,true));$('logout').onclick=async()=>{try{await api('/auth/logout',{});location.reload();}catch(e){notify(e.message,true);}};
$('freeze-btn').onclick=async()=>{const reason=prompt(me.control.frozen?'请记录解除冻结的对账结论':'请记录冻结原因');if(!reason)return;try{await api('/api/control/freeze',{frozen:!me.control.frozen,reason});await load();}catch(e){notify(e.message,true);}};
$('audit-btn').onclick=async()=>{try{const project=activeProject.id,rows=await api('/api/audit?project_id='+project);if(activeProject?.id!==project)return;$('audit-list').replaceChildren();for(const r of rows){const n=node('div',undefined,'audit-row');n.append(node('time',stamp(r.created_at)),node('span',r.actor_name),node('span',r.action+' · '+r.result));$('audit-list').append(n);}$('audit-panel').hidden=false;}catch(e){notify(e.message,true);}};$('close-audit').onclick=()=>$('audit-panel').hidden=true;
let configRevision=null,configMembers=[];
function personLabel(person){return person?((person.name||person.username)+' (@'+person.username+')'):'待配置';}
function snapshotFacts(task){const p=task.policy,m=(p.modules||[]).find(x=>x.key===p.module_key);const section=node('div',undefined,'snapshot');section.append(node('h3','创建时的配置 · v'+p.version));if(m){section.append(node('p',m.name+' · '+m.path_prefix),node('p','负责人：'+personLabel(m.owner)),node('p','审核人：'+personLabel(m.reviewer)));}else section.append(node('p','早期任务，未记录模块角色'));section.append(node('p','此处保留创建时的安排，后续配置变更不会覆盖。','fine'));return section;}
function labelled(text,control){const label=node('label',text);label.append(control);return label;}
function memberSelect(value,minimum,editable){const s=node('select');const empty=node('option','待配置');empty.value='';s.append(empty);for(const m of configMembers.filter(x=>x.access_level>=minimum)){const option=node('option',personLabel(m));option.value=m.id;s.append(option);}if(value&&!configMembers.some(x=>x.id===value.id)){const o=node('option',personLabel(value)+(editable?' · 需重新核实':''));o.value=value.id;s.append(o);}s.value=value?.id||'';s.disabled=!editable;return s;}
function addModuleRow(module={key:'',name:'',path_prefix:'.',owner:null,reviewer:null}){const editable=!me.read_only&&projectLevel()>=40,row=node('fieldset',undefined,'module-row');const key=node('input'),name=node('input'),path=node('input');for(const i of [key,name,path]){i.required=true;i.disabled=!editable;}key.value=module.key;key.maxLength=40;key.pattern='[a-z][a-z0-9_-]*';name.value=module.name;name.maxLength=80;path.value=module.path_prefix;path.maxLength=200;const owner=memberSelect(module.owner,30,editable),reviewer=memberSelect(module.reviewer,40,editable);row.append(labelled('模块标识',key),labelled('模块名称',name),labelled('仓库相对目录',path),labelled('负责人',owner),labelled('审核人',reviewer));if(editable){const remove=node('button','删除模块','subtle');remove.type='button';remove.onclick=()=>row.remove();row.append(remove);}row.fields={key,name,path,owner,reviewer};$('config-modules').append(row);}
function addAnalysisRepoRow(repo={gitlab_project_id:4,repository:'pwl/vue-next-admin',default_branch:'master',work_dir:'/var/lib/fde-agent/projects/vue-next-admin',owner:null,reviewer:null,mode:'read-only-analysis'}){const editable=!me.read_only&&projectLevel()>=40,row=node('fieldset',undefined,'module-row');const id=node('input'),path=node('input'),branch=node('input'),dir=node('input');for(const i of [id,path,branch,dir]){i.required=true;i.disabled=!editable;}id.type='number';id.min='1';id.value=repo.gitlab_project_id||'';path.value=repo.repository||'';branch.value=repo.default_branch||'';dir.value=repo.work_dir||'';const owner=memberSelect(repo.owner,30,editable),reviewer=memberSelect(repo.reviewer,40,editable);row.append(labelled('GitLab 项目 ID',id),labelled('仓库路径',path),labelled('默认分支',branch),labelled('独立工作目录',dir),labelled('负责人',owner),labelled('审核人',reviewer),node('p','模式：只读分析 · 不接入自动修复','fine'));if(editable){const remove=node('button','删除登记','subtle');remove.type='button';remove.onclick=()=>row.remove();row.append(remove);}row.fields={id,path,branch,dir,owner,reviewer};$('config-analysis-repositories').append(row);}
$('config-btn').onclick=async()=>{try{const project=activeProject.id,editable=!me.read_only&&projectLevel()>=40;const revision=await api(projectUrl('/config',project));const members=editable?await api(projectUrl('/members',project)):[];if(activeProject?.id!==project)return;configRevision=revision;configMembers=members;$('config-version').textContent='v'+configRevision.version;$('config-message').textContent='';$('config-enabled').checked=configRevision.config.enabled;$('config-enabled').disabled=!editable;$('config-modules').replaceChildren();for(const module of configRevision.config.modules)addModuleRow(module);$('config-analysis-repositories').replaceChildren();for(const repo of (configRevision.config.analysis_repositories||[]))addAnalysisRepoRow(repo);$('config-reason').value='';$('config-reason').disabled=!editable;$('config-reason').required=editable;$('save-config').hidden=!editable;$('add-module').hidden=!editable;$('add-analysis-repo').hidden=!editable;$('config-history').replaceChildren();if(editable){const history=await api(projectUrl('/config/history',project));if(activeProject?.id!==project)return;for(const h of history){const details=node('details'),summary=node('summary','v'+h.version+' · '+h.actor_name+' · '+stamp(h.created_at));details.append(summary,node('p',h.reason));for(const m of h.config.modules)details.append(node('p',m.name+' ['+m.key+'] · '+m.path_prefix+' · 负责人 '+personLabel(m.owner)+' · 审核人 '+personLabel(m.reviewer)));for(const repo of (h.config.analysis_repositories||[]))details.append(node('p','分析仓库 '+repo.repository+' · '+repo.default_branch+' · 负责人 '+personLabel(repo.owner)+' · 审核人 '+personLabel(repo.reviewer)));details.append(node('p',h.config.enabled?'允许模拟':'模拟已停用'));$('config-history').append(details);}}else $('config-history').append(node('p','版本记录由项目维护者查看。','fine'));$('config-dialog').showModal();}catch(e){notify(e.message,true);}};
$('add-module').onclick=()=>{if($('config-modules').children.length<20)addModuleRow();};$('close-config').onclick=()=>$('config-dialog').close();
$('add-analysis-repo').onclick=()=>{if($('config-analysis-repositories').children.length<20)addAnalysisRepoRow();};
$('config-form').onsubmit=async e=>{e.preventDefault();const button=$('save-config');button.disabled=true;try{const modules=Array.from($('config-modules').children).map(row=>{const f=row.fields;return {key:f.key.value,name:f.name.value,path_prefix:f.path.value,owner_id:f.owner.value?Number(f.owner.value):null,reviewer_id:f.reviewer.value?Number(f.reviewer.value):null};});const analysis_repositories=Array.from($('config-analysis-repositories').children).map(row=>{const f=row.fields;return {gitlab_project_id:Number(f.id.value),repository:f.path.value,default_branch:f.branch.value,work_dir:f.dir.value,owner_id:Number(f.owner.value),reviewer_id:Number(f.reviewer.value),mode:'read-only-analysis'};});const result=await api(projectUrl('/config'),{expected_version:configRevision.version,reason:$('config-reason').value,enabled:$('config-enabled').checked,modules,analysis_repositories});$('config-dialog').close();notify('项目配置已保存为 v'+result.version+'，已有任务保留原配置。');}catch(e){$('config-message').textContent=e.message;}finally{button.disabled=false;}};
async function renderEvidence(data){const t=data.task,section=node('section',undefined,'evidence-section');section.append(node('h3','模拟执行与证据'),node('p','仅记录后台流程；未运行代码或测试命令。模拟确认不代表代码或发布审批。','fine'));const status={running:'模拟中',completed:'模拟完成',invalidated:'已失效'};if(!data.executions.length)section.append(node('p','暂无独立执行记录。早期验收任务保留原时间线，不补造证据。','fine'));for(const run of data.executions){const card=node('div',undefined,'execution-card');card.append(node('strong',status[run.status]||run.status),node('p','批次 '+run.id.slice(0,8)+' · 配置 v'+run.config_version+' · '+stamp(run.started_at),'fine'));for(const artifact of data.artifacts.filter(a=>a.execution_id===run.id)){const a=node('a','下载模拟流程证据 ↘','evidence-link');a.href='/api/tasks/'+t.id+'/artifacts/'+artifact.id+'/download';a.setAttribute('download','');card.append(a,node('p','SHA256 '+artifact.digest,'digest'));}section.append(card);}const history=node('div',undefined,'review-history');history.append(node('h3','人工模拟确认记录'));const names={request:'发起模拟确认',approve:'记录模拟确认通过',reject:'记录模拟确认拒绝'};for(const record of data.approvals){history.append(node('p',(names[record.kind]||record.kind)+' · '+record.actor_name+' · '+stamp(record.created_at)),node('p',record.reason,'fine'));}if(!data.approvals.length)history.append(node('p','尚无确认记录。','fine'));section.append(history);const artifact=data.artifacts.find(a=>a.execution_id===t.execution_id);if(!me.read_only&&projectLevel()>=40&&t.state==='review'&&artifact){const revision=await api(projectUrl('/config',t.project_id));if(activeProject?.id!==t.project_id||current!==t.id)return;if(revision.version!==t.policy.version||!revision.config.enabled){section.append(node('p','当前配置已变化或模拟已停用，本任务保留为历史记录。','fine'));}else{const request=data.approvals.find(r=>r.kind==='request'&&r.execution_id===t.execution_id);const decided=request&&data.approvals.some(r=>r.request_id===request.id);const module=(t.policy.modules||[]).find(m=>m.key===t.policy.module_key);const kinds=!request?['request']:!decided&&request.task_version+1===t.version&&module?.reviewer?.id===me.id?['approve','reject']:[];for(const kind of kinds){const b=node('button',names[kind],'subtle');b.type='button';b.onclick=async()=>{const reason=prompt('请记录模拟确认说明（不代表代码或发布审批）');if(!reason)return;b.disabled=true;try{await api('/api/tasks/'+t.id+'/reviews',{action:kind,expected_version:t.version,event_key:crypto.randomUUID(),execution_id:t.execution_id,artifact_id:artifact.id,artifact_digest:artifact.digest,request_id:kind==='request'?null:request.id,reason});await select(t.id);}catch(e){notify(e.message,true);}finally{b.disabled=false;}};section.append(b);}if(request&&!decided)section.append(node('p','指定审核人：'+personLabel(module?.reviewer)+'。只有此账号可决定。','fine'));}}$('detail').append(section);}
load();
