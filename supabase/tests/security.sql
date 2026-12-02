begin;
do $$
declare
  item record;
  visitor text;
begin
  assert (select count(*)=15 and bool_and(c.relrowsecurity)
    from pg_class c join pg_namespace n on c.relnamespace=n.oid
    where n.nspname in ('inventory','inventory_checkpoints') and c.relkind='r'), 'all 15 tables have RLS';
  foreach visitor in array array['anon','authenticated'] loop
    assert not has_schema_privilege(visitor,'inventory','USAGE'), 'private inventory schema';
    assert not has_schema_privilege(visitor,'inventory_checkpoints','USAGE'), 'private checkpoint schema';
    for item in select c.oid from pg_class c join pg_namespace n on c.relnamespace=n.oid
      where n.nspname in ('inventory','inventory_checkpoints') and c.relkind='r'
    loop
      assert not has_table_privilege(visitor,item.oid,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER'), 'visitor table ACL';
    end loop;
    for item in select p.oid from pg_proc p join pg_namespace n on p.pronamespace=n.oid
      where n.nspname='inventory' or (n.nspname='public' and p.proname like 'inventory\_%')
    loop
      assert not has_function_privilege(visitor,item.oid,'EXECUTE'), 'visitor function ACL';
    end loop;
  end loop;
  assert (select count(*)=4 and bool_and(not p.prosecdef and has_function_privilege('service_role',p.oid,'EXECUTE'))
    from pg_proc p join pg_namespace n on p.pronamespace=n.oid
    where n.nspname='public' and p.proname like 'inventory\_%'), 'service-only invoker RPCs';
  assert not has_function_privilege('service_role','inventory.reset_demo(text)','EXECUTE'), 'reset reserved';
  assert not has_function_privilege('service_role','inventory.advance_clock(uuid,integer)','EXECUTE'), 'clock reserved';
  assert not has_function_privilege('service_role','inventory.receive_due(uuid)','EXECUTE'), 'receipts reserved';
  assert not has_schema_privilege('inventory_checkpoint_writer','inventory','USAGE'), 'checkpoint role isolated';
  assert has_table_privilege('inventory_checkpoint_writer','inventory_checkpoints.checkpoints','INSERT'), 'checkpoint writer grant';
  assert not has_table_privilege('inventory_checkpoint_writer','inventory_checkpoints.checkpoint_migrations','INSERT'), 'checkpoint version grant';
  assert (select count(*)=7 and bool_and(i.indisvalid) from pg_index i
    join pg_class c on c.oid=i.indexrelid join pg_namespace n on n.oid=c.relnamespace
    where n.nspname='inventory_checkpoints'), 'checkpoint indexes';
  assert exists (select 1 from pg_indexes where schemaname='inventory' and tablename='purchase_orders'
    and indexdef like '%(run_id, due_on)%'), 'due order index';
end $$;
set local role service_role;
do $$
declare
  run uuid;
  draft inventory.purchase_orders;
begin
  select run_id into strict run from inventory.demo_state;
  assert public.inventory_context(run)->'state'->>'scenario'='disruption', 'service RPC context';
  draft := public.inventory_create_draft(run,gen_random_uuid(),'WEST','[{"sku":"PAPER","units":100}]');
  assert draft.total=600, 'service RPC pricing';
  assert (public.inventory_send(run,draft.id)).status='sent', 'service RPC send';
  assert public.inventory_log_decision(run,'Transactional security test') is not null, 'service RPC audit';
end $$;
reset role;
-- Role membership is temporary and disappears with the rest of the test.
grant inventory_checkpoint_writer to postgres;
set local role inventory_checkpoint_writer;
insert into inventory_checkpoints.checkpoints (thread_id,checkpoint_id,checkpoint)
values ('security-test','test','{}');
reset role;
select 'Stage 1 privileges, RLS, indexes, and service-role execution assertions passed' as result;
rollback;
