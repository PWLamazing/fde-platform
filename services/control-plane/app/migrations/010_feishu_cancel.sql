-- Restricted Feishu cancellation. The intake role receives EXECUTE only; it
-- never receives general UPDATE privileges on tasks, executions or leases.
DROP FUNCTION IF EXISTS feishu_cancel_task(uuid,bigint,text);
CREATE OR REPLACE FUNCTION feishu_cancel_task(
  p_task_id uuid, p_creator_id bigint, p_event_key text,
  p_binding_key text, p_binding_version integer)
RETURNS TABLE(status text, replayed boolean, error_status integer, error_code text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
DECLARE
  parent tasks%ROWTYPE;
  child tasks%ROWTYPE;
  lease worker_leases%ROWTYPE;
  prior task_events%ROWTYPE;
  current_binding feishu_bindings%ROWTYPE;
  next_version integer;
BEGIN
  IF p_event_key IS NULL OR p_event_key !~ '^[0-9a-f]{64}$' THEN
    RETURN QUERY SELECT NULL::text,false,422,'invalid-event-key'; RETURN;
  END IF;
  IF p_binding_key IS NULL OR p_binding_key !~ '^[0-9a-f]{64}$'
     OR p_binding_version IS NULL OR p_binding_version < 1 THEN
    RETURN QUERY SELECT NULL::text,false,422,'invalid-binding-snapshot'; RETURN;
  END IF;
  SELECT * INTO parent FROM public.tasks WHERE id=p_task_id AND project_id=1
    AND source='feishu-intake' AND creator_id=p_creator_id FOR UPDATE;
  IF NOT FOUND THEN
    RETURN QUERY SELECT NULL::text,false,404,'task-not-found-or-not-visible'; RETURN;
  END IF;
  SELECT * INTO current_binding FROM public.feishu_bindings
    WHERE binding_key=p_binding_key FOR SHARE;
  IF NOT FOUND OR NOT current_binding.enabled OR current_binding.project_id<>parent.project_id
     OR current_binding.gitlab_user_id<>p_creator_id
     OR current_binding.version<>p_binding_version
     OR parent.policy->>'feishu_binding_key' IS DISTINCT FROM p_binding_key
     OR parent.policy->>'feishu_binding_version' IS DISTINCT FROM p_binding_version::text THEN
    RETURN QUERY SELECT NULL::text,false,409,'binding-changed-during-cancel'; RETURN;
  END IF;
  SELECT * INTO prior FROM public.task_events WHERE task_id=parent.id AND event_key='feishu-cancel-'||p_event_key;
  IF FOUND THEN
    RETURN QUERY SELECT 'cancelled'::text,true,NULL::integer,NULL::text; RETURN;
  END IF;
  IF parent.state='cancelled' THEN
    INSERT INTO public.task_events(task_id,event_key,payload_hash,actor_id,actor_name,action,old_state,new_state,version,execution_id,data)
      VALUES(parent.id,'feishu-cancel-'||p_event_key,repeat('0',64),p_creator_id,'feishu-user','feishu.cancel','cancelled','cancelled',parent.version,parent.execution_id,'{"replayed":true}'::jsonb);
    RETURN QUERY SELECT 'cancelled'::text,true,NULL::integer,NULL::text; RETURN;
  END IF;
  IF parent.state NOT IN ('new','ready','simulating','review','frozen') THEN
    RETURN QUERY SELECT NULL::text,false,409,'task-state-does-not-allow-cancel'; RETURN;
  END IF;

  SELECT t.* INTO child FROM public.intake_execution_links l JOIN public.tasks t ON t.id=l.task_id
    WHERE l.parent_id=parent.id FOR UPDATE;
  IF FOUND THEN
    IF child.state NOT IN ('ready','simulating','review','frozen','cancelled') THEN
      RETURN QUERY SELECT NULL::text,false,409,'linked-task-state-does-not-allow-cancel'; RETURN;
    END IF;
    SELECT * INTO lease FROM public.worker_leases WHERE task_id=child.id AND status='active' FOR UPDATE;
    IF FOUND THEN
      UPDATE public.worker_leases SET status='cancelled',finished_at=now(),result=jsonb_build_object('cancelled',true,'source','feishu.cancel') WHERE id=lease.id;
      UPDATE public.executions SET status='invalidated',finished_at=now(),result=jsonb_build_object('cancelled',true,'source','feishu.cancel') WHERE id=lease.execution_id AND status='running';
    END IF;
    IF child.state <> 'cancelled' THEN
      UPDATE public.tasks SET state='cancelled',version=version+1,execution_id=NULL,updated_at=now() WHERE id=child.id RETURNING version INTO next_version;
      INSERT INTO public.task_events(task_id,event_key,payload_hash,actor_id,actor_name,action,old_state,new_state,version,execution_id,data)
        VALUES(child.id,'feishu-cancel-child-'||p_event_key,repeat('0',64),p_creator_id,'feishu-user','feishu.cancel',child.state,'cancelled',next_version,child.execution_id,jsonb_build_object('parent_id',parent.id));
    END IF;
  END IF;
  UPDATE public.tasks SET state='cancelled',version=version+1,execution_id=NULL,updated_at=now() WHERE id=parent.id RETURNING version INTO next_version;
  INSERT INTO public.task_events(task_id,event_key,payload_hash,actor_id,actor_name,action,old_state,new_state,version,execution_id,data)
    VALUES(parent.id,'feishu-cancel-'||p_event_key,repeat('0',64),p_creator_id,'feishu-user','feishu.cancel',parent.state,'cancelled',next_version,parent.execution_id,jsonb_build_object('child_id',child.id));
  INSERT INTO public.audit_logs(actor_id,actor_name,project_id,task_id,action,result,data)
    VALUES(p_creator_id,'feishu-user',1,parent.id,'feishu.cancel','ok',jsonb_build_object('event_key',p_event_key,'child_id',child.id));
  RETURN QUERY SELECT 'cancelled'::text,false,NULL::integer,NULL::text;
END $$;
REVOKE ALL ON FUNCTION feishu_cancel_task(uuid,bigint,text,text,integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION feishu_cancel_task(uuid,bigint,text,text,integer) TO fde_feishu_intake;
DO $$ BEGIN
  IF current_database()='fde_control_test' THEN
    GRANT EXECUTE ON FUNCTION feishu_cancel_task(uuid,bigint,text,text,integer) TO fde_control_test;
  END IF;
END $$;
