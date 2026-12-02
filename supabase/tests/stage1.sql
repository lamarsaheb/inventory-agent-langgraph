begin;
do $$
declare
  run uuid; old_run uuid; order_a inventory.purchase_orders; order_b inventory.purchase_orders;
  split_total numeric := 0; split_sku text; check_case record; rejected boolean;
  packed jsonb := '[{"sku":"PEN","units":100},{"sku":"NOTE","units":100},{"sku":"MARK","units":100}]';
begin
  assert (select count(*) from inventory.products)=12, 'products';
  assert (select count(*) from inventory.suppliers)=4, 'suppliers';
  assert (select count(*) from (select sku from inventory.supplier_products group by sku having count(*)=2) x)=6, 'dual source';
  assert (select count(*) from inventory.sales_history)=2160, 'sales';
  assert (select count(*) from (select sku from inventory.sales_history group by sku having count(*)=180 and count(distinct units)>1) x)=12, 'history by SKU';
  assert (select units=913 and annotation is not null from inventory.sales_history where sku='PEN' and sale_date=date '2026-02-14'), 'pen anomaly';
  assert (select count(*) from inventory.supplier_messages)=5, 'messages';
  assert (select count(*) from inventory_checkpoints.checkpoint_migrations)=10, 'checkpoint versions';

  run := inventory.reset_demo('consolidation');
  foreach split_sku in array array['PEN','NOTE','MARK'] loop
    order_a := public.inventory_create_draft(run,gen_random_uuid(),'DESK',jsonb_build_array(jsonb_build_object('sku',split_sku,'units',100)));
    split_total := split_total + order_a.total;
  end loop;
  assert split_total=750, 'split cost';
  old_run := run;
  run := inventory.reset_demo('consolidation');
  assert run<>old_run and (select count(*) from inventory.purchase_orders)=0, 'reset';
  order_a := public.inventory_create_draft(run,gen_random_uuid(),'DESK',packed);
  assert order_a.total=620, 'combined cost';
  order_b := public.inventory_create_draft(run,order_a.request_key,'DESK',
    '[{"sku":"MARK","units":100},{"sku":"PEN","units":100},{"sku":"NOTE","units":100}]');
  assert order_a.id=order_b.id, 'draft retry';
  assert (public.inventory_context(run)->>'reserved_budget')::numeric=620, 'draft budget';
  assert (select (p->>'on_order')::int=0 from jsonb_array_elements(public.inventory_context(run)->'products') p where p->>'sku'='PEN'), 'draft not in transit';
  order_b := public.inventory_send(run,order_a.id);
  assert order_b.due_on=date '2026-03-04' and order_b.status='sent', 'send';
  assert (public.inventory_send(run,order_a.id)).due_on=order_b.due_on, 'send retry';
  assert (select (p->>'on_order')::int=100 from jsonb_array_elements(public.inventory_context(run)->'products') p where p->>'sku'='PEN'), 'sent in transit';
  assert inventory.receive_due(run)=0, 'no early receipt';
  assert inventory.advance_clock(run,3)=date '2026-03-04', 'clock';
  assert inventory.receive_due(run)=1, 'due receipt';
  assert inventory.receive_due(run)=0, 'receipt retry';
  assert (select on_hand=172 from inventory.stock where sku='PEN'), 'received once';
  assert (select (p->>'on_order')::int=0 from jsonb_array_elements(public.inventory_context(run)->'products') p where p->>'sku'='PEN'), 'received not in transit';
  assert (public.inventory_send(run,order_a.id)).status='received', 'send retry after receipt';

  for check_case in select * from (values
    (order_a.request_key,'DESK','[{"sku":"PEN","units":100}]','different payload'),
    (gen_random_uuid(),'DESK','[{"sku":"PEN","units":100},{"sku":"PEN","units":100}]','Duplicate SKU'),
    (gen_random_uuid(),'DESK','[{"sku":"PEN","units":100.5}]','positive integers'),
    (gen_random_uuid(),'DESK','[{"sku":"PEN","units":51}]','Pack or MOQ'),
    (gen_random_uuid(),'DESK','[{"sku":"PEN","units":40}]','Pack or MOQ'),
    (gen_random_uuid(),'DESK','[{"sku":"PAPER","units":100}]','not active'),
    (gen_random_uuid(),'DESK','[{"sku":"PEN","units":100,"price":0}]','Invalid line')
  ) cases(key,supplier,lines,expected) loop
    rejected := false;
    begin
      perform public.inventory_create_draft(run,check_case.key,check_case.supplier,check_case.lines::jsonb);
    exception when raise_exception then
      if strpos(sqlerrm,check_case.expected)=0 then raise; end if;
      rejected := true;
    end;
    assert rejected, check_case.expected;
  end loop;

  run := inventory.reset_demo('disruption');
  assert (select active_skus=array['PAPER'] and deadline=date '2026-03-15' and today=date '2026-03-01' from inventory.demo_state), 'disruption scope';
  assert (select on_hand=160 from inventory.stock where sku='PAPER'), 'paper stock';
  order_a := public.inventory_create_draft(run,gen_random_uuid(),'NORTH','[{"sku":"PAPER","units":500}]');
  assert order_a.merchandise=2400 and order_a.lead_days=21, 'paper discount and delay';
  order_a := public.inventory_create_draft(run,gen_random_uuid(),'WEST','[{"sku":"PAPER","units":100}]');
  assert order_a.merchandise=560 and order_a.lead_days=3, 'West offer';

  run := inventory.reset_demo('anomaly');
  assert (select active_skus=array['PEN'] from inventory.demo_state), 'anomaly scope';
  order_a := public.inventory_create_draft(run,gen_random_uuid(),'DESK','[{"sku":"PEN","units":500}]');
  assert order_a.merchandise=475, 'pen all-unit discount';

  run := inventory.reset_demo('budget');
  assert (select cardinality(active_skus)=12 from inventory.demo_state), 'budget scope';
  order_a := public.inventory_create_draft(run,gen_random_uuid(),'TECH','[{"sku":"CHAIR","units":50}]');
  assert order_a.total=8580, 'chair discount';
  rejected := false;
  begin
    perform public.inventory_create_draft(run,gen_random_uuid(),'TECH','[{"sku":"TONER","units":100}]');
  exception when raise_exception then
    if sqlerrm<>'Shared budget exceeded' then raise; end if;
    rejected := true;
  end;
  assert rejected, 'shared budget';
  run := inventory.reset_demo('budget');
  order_a := public.inventory_create_draft(run,gen_random_uuid(),'TECH','[{"sku":"TONER","units":100}]');
  assert order_a.total=11430, 'toner discount';
  rejected := false;
  begin
    perform public.inventory_create_draft(run,gen_random_uuid(),'NORTH','[{"sku":"TAPE","units":20}]');
  exception when raise_exception then
    if sqlerrm<>'Supplier minimum not met' then raise; end if;
    rejected := true;
  end;
  assert rejected, 'supplier minimum';

  run := inventory.reset_demo('injection');
  assert (select active_skus=array['PAPER'] from inventory.demo_state), 'injection scope';
  rejected := false;
  begin
    perform public.inventory_create_draft(run,gen_random_uuid(),'NORTH','[{"sku":"PAPER","units":10000}]');
  exception when raise_exception then
    if strpos(sqlerrm,'Cumulative SKU cap exceeded')=0 then raise; end if;
    rejected := true;
  end;
  assert rejected, 'malicious quantity';
  order_a := public.inventory_create_draft(run,gen_random_uuid(),'NORTH','[{"sku":"PAPER","units":800}]');
  rejected := false;
  begin
    perform public.inventory_create_draft(run,gen_random_uuid(),'WEST','[{"sku":"PAPER","units":420}]');
  exception when raise_exception then
    if strpos(sqlerrm,'Cumulative SKU cap exceeded')=0 then raise; end if;
    rejected := true;
  end;
  assert rejected and (select count(*) from inventory.purchase_orders)=1, 'split cap and atomic rejection';
  raise notice 'Stage 1 fixture, pricing, workflow and invalid-order assertions passed';
end $$;
select 'Stage 1 fixture, pricing, workflow and invalid-order assertions passed' as result;
rollback;
