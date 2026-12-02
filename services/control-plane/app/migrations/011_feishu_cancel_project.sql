-- Additive cancellation for unclaimed tasks in additional projects.
-- The original Sample routine and its grants remain available.
CREATE OR REPLACE FUNCTION public.feishu_cancel_project_task(
  p_task_id uuid, p_project_id integer, p_creator_id bigint, p_event_key text,
  p_binding_key text, p_binding_version integer)
RETURNS TABLE(status text, replayed boolean, error_status integer, error_code text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
DECLARE
  parent public.tasks%ROWTYPE;
  child public.tasks%ROWTYPE;
  binding public.feishu_bindings%ROWTYPE;
  next_version integer;
BEGIN
  IF p_project_id IS NULL OR p_project_id<=1 OR p_event_key IS NULL OR p_event_key !~ '^[0-9a-f]{64}$'
     OR p_binding_key IS NULL OR p_binding_key !~ '^[0-9a-f]{64}$'
     OR p_binding_version IS NULL OR p_binding_version<1 THEN
    RETURN QUERY SELECT NULL::text,false,422,'invalid-cancel-scope'; RETURN;
  END IF;
  -- Match intake and claim lock order before inspecting any task state.
  PERFORM 1 FROM public.control_settings WHERE id=1 FOR UPDATE;
  SELECT * INTO parent FROM public.tasks WHERE id=p_task_id AND project_id=p_project_id
    AND creator_id=p_creator_id AND source='feishu-intake' FOR UPDATE;
  IF NOT FOUND THEN
    RETURN QUERY SELECT NULL::text,false,404,'task-not-found-or-not-visible'; RETURN;
  END IF;
  SELECT * INTO binding FROM public.feishu_bindings WHERE binding_key=p_binding_key FOR SHARE;
  IF NOT FOUND OR NOT binding.enabled OR binding.gitlab_user_id<>p_creator_id OR binding.version<>p_binding_version
     OR parent.policy->>'feishu_binding_key' IS DISTINCT FROM p_binding_key
     OR parent.policy->>'feishu_binding_version' IS DISTINCT FROM p_binding_version::text
     OR NOT EXISTS (SELECT FROM public.feishu_receipts r WHERE r.task_id=parent.id
                      AND r.binding_key=p_binding_key AND r.binding_version=p_binding_version) THEN
    RETURN QUERY SELECT NULL::text,false,409,'binding-changed-during-cancel'; RETURN;
  END IF;
  IF parent.state='cancelled' THEN
    RETURN QUERY SELECT 'cancelled'::text,true,NULL::integer,NULL::text; RETURN;
  END IF;
  SELECT t.* INTO child FROM public.intake_execution_links l
    JOIN public.tasks t ON t.id=l.task_id WHERE l.parent_id=parent.id FOR UPDATE OF t;
  IF child.id IS NOT NULL AND (child.project_id<>parent.project_id OR child.source<>'feishu-linked-execution'
                              OR child.creator_id<>parent.creator_id) THEN
    RETURN QUERY SELECT NULL::text,false,409,'linked-task-scope-mismatch'; RETURN;
  END IF;
  IF parent.state<>'new' OR parent.execution_id IS NOT NULL
     OR (child.id IS NOT NULL AND (child.state<>'ready' OR child.execution_id IS NOT NULL))
     OR EXISTS (SELECT FROM public.worker_leases w WHERE w.task_id IN (parent.id,child.id))
     OR EXISTS (SELECT FROM public.executions e WHERE e.task_id IN (parent.id,child.id))
     OR EXISTS (SELECT FROM public.external_actions a WHERE a.task_id IN (parent.id,child.id)) THEN
    RETURN QUERY SELECT NULL::text,false,409,'execution-reconciliation-required'; RETURN;
  END IF;
  IF child.id IS NOT NULL THEN
    UPDATE public.tasks SET state='cancelled',version=version+1,updated_at=now()
      WHERE id=child.id RETURNING version INTO next_version;
    INSERT INTO public.task_events(task_id,event_key,payload_hash,actor_id,actor_name,action,old_state,new_state,version,data)
      VALUES(child.id,'feishu-cancel-child-'||p_event_key,repeat('0',64),p_creator_id,'feishu-user',
             'feishu.cancel',child.state,'cancelled',next_version,jsonb_build_object('parent_id',parent.id));
  END IF;
  UPDATE public.tasks SET state='cancelled',version=version+1,updated_at=now()
    WHERE id=parent.id RETURNING version INTO next_version;
  INSERT INTO public.task_events(task_id,event_key,payload_hash,actor_id,actor_name,action,old_state,new_state,version,data)
    VALUES(parent.id,'feishu-cancel-'||p_event_key,repeat('0',64),p_creator_id,'feishu-user',
           'feishu.cancel',parent.state,'cancelled',next_version,jsonb_build_object('child_id',child.id));
  INSERT INTO public.audit_logs(actor_id,actor_name,project_id,task_id,action,result,data)
    VALUES(p_creator_id,'feishu-user',parent.project_id,parent.id,'feishu.cancel','ok',
           jsonb_build_object('event_key',p_event_key,'child_id',child.id));
  RETURN QUERY SELECT 'cancelled'::text,false,NULL::integer,NULL::text;
END $$;
REVOKE ALL ON FUNCTION public.feishu_cancel_project_task(uuid,integer,bigint,text,text,integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.feishu_cancel_project_task(uuid,integer,bigint,text,text,integer) TO fde_feishu_intake;
