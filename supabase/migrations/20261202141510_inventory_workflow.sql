create function inventory.lock_run(p_run_id uuid) returns inventory.demo_state
language plpgsql security invoker set search_path = ''
as $$
declare state inventory.demo_state;
begin
  select * into state from inventory.demo_state where singleton for update;
  if not found or state.run_id is distinct from p_run_id then raise exception 'Stale or unknown run'; end if;
  return state;
end $$;

create function public.inventory_context(p_run_id uuid) returns jsonb
language plpgsql stable security invoker set search_path = ''
as $$
declare state inventory.demo_state;
begin
  select * into state from inventory.demo_state where singleton and run_id = p_run_id;
  if not found then raise exception 'Stale or unknown run'; end if;
  return jsonb_build_object(
    'state', to_jsonb(state) - 'singleton',
    'reserved_budget', (select coalesce(sum(total),0) from inventory.purchase_orders where run_id=p_run_id),
    'products', (select jsonb_agg(to_jsonb(p) || jsonb_build_object('on_hand', s.on_hand,
      'on_order', coalesce(l.in_transit,0), 'reserved_units',coalesce(l.reserved,0)) order by p.sku)
      from inventory.products p join inventory.stock s using (sku)
      left join lateral (select sum(pl.units) as reserved, sum(pl.units) filter (where po.status='sent') as in_transit
        from inventory.po_lines pl join inventory.purchase_orders po on po.id=pl.order_id
        where pl.sku=p.sku and po.run_id=p_run_id) l on true
      where p.sku=any(state.active_skus)),
    'offers', (select jsonb_agg(to_jsonb(o) || jsonb_build_object(
      'effective_lead_days', case when state.scenario='disruption' and o.supplier='NORTH' and o.sku='PAPER' then 21 else o.lead_days end,
      'supplier_terms',to_jsonb(s), 'price_breaks',coalesce((select jsonb_agg(to_jsonb(b) - 'supplier' - 'sku' order by b.minimum_units)
        from inventory.price_breaks b where b.supplier=o.supplier and b.sku=o.sku),'[]'::jsonb))
      order by o.sku,o.supplier) from inventory.supplier_products o join inventory.suppliers s using (supplier)
      where o.sku=any(state.active_skus)),
    'sales_history', (select jsonb_agg(to_jsonb(h) order by h.sku,h.sale_date) from inventory.sales_history h
      where h.sku=any(state.active_skus)),
    'supplier_message', (select to_jsonb(m) from inventory.supplier_messages m where m.scenario=state.scenario)
  );
end $$;

create function public.inventory_create_draft(p_run_id uuid, p_request_key uuid, p_supplier text, p_lines jsonb)
returns inventory.purchase_orders
language plpgsql security invoker set search_path = ''
as $$
declare
  state inventory.demo_state;
  existing inventory.purchase_orders;
  terms inventory.suppliers;
  line record;
  normalized jsonb;
  priced jsonb := '[]';
  merchandise numeric := 0;
  shipping numeric;
  lead_days integer := 0;
begin
  state := inventory.lock_run(p_run_id);
  if p_request_key is null then raise exception 'Request key is required'; end if;
  if jsonb_typeof(p_lines) is distinct from 'array' then raise exception 'Lines must be an array'; end if;
  if jsonb_array_length(p_lines) not between 1 and 12 then raise exception 'Expected 1 to 12 lines'; end if;
  for line in select value as item from jsonb_array_elements(p_lines) loop
    if jsonb_typeof(line.item) is distinct from 'object' then raise exception 'Invalid line'; end if;
    if jsonb_typeof(line.item->'sku') is distinct from 'string'
       or jsonb_typeof(line.item->'units') is distinct from 'number'
       or line.item - 'sku' - 'units' <> '{}'::jsonb then raise exception 'Invalid line'; end if;
    if (line.item->>'units')::numeric not between 1 and 2147483647
       or trunc((line.item->>'units')::numeric) <> (line.item->>'units')::numeric
       then raise exception 'Units must be positive integers'; end if;
  end loop;
  select jsonb_agg(jsonb_build_object('sku',item->>'sku','units',((item->>'units')::numeric)::integer) order by item->>'sku')
    into normalized from jsonb_array_elements(p_lines) as t(item);
  if (select count(distinct item->>'sku') from jsonb_array_elements(normalized) as t(item)) <> jsonb_array_length(normalized)
    then raise exception 'Duplicate SKU'; end if;

  select * into existing from inventory.purchase_orders where run_id=p_run_id and request_key=p_request_key;
  if found then
    if existing.supplier is distinct from p_supplier or existing.request_lines is distinct from normalized
      then raise exception 'Request key already used with different payload'; end if;
    return existing;
  end if;

  select * into terms from inventory.suppliers where supplier=p_supplier;
  if not found then raise exception 'Unknown supplier'; end if;
  for line in
    select requested.sku,requested.units,o.pack,o.moq,o.lead_days,p.cumulative_cap,
      coalesce(b.unit_price,o.unit_price) as price
    from jsonb_to_recordset(normalized) as requested(sku text,units integer)
    left join inventory.products p on p.sku=requested.sku
    left join inventory.supplier_products o on o.sku=requested.sku and o.supplier=p_supplier
    left join lateral (select unit_price from inventory.price_breaks
      where supplier=p_supplier and sku=requested.sku and minimum_units<=requested.units
      order by minimum_units desc limit 1) b on true
  loop
    if not (line.sku=any(state.active_skus)) then raise exception 'SKU is not active: %',line.sku; end if;
    if line.pack is null then raise exception 'Supplier does not offer SKU: %',line.sku; end if;
    if line.units < line.moq or line.units % line.pack <> 0 then raise exception 'Pack or MOQ violation: %',line.sku; end if;
    if line.units::bigint + (select coalesce(sum(l.units),0) from inventory.po_lines l
      join inventory.purchase_orders o on o.id=l.order_id where o.run_id=p_run_id and l.sku=line.sku) > line.cumulative_cap
      then raise exception 'Cumulative SKU cap exceeded: %',line.sku; end if;
    merchandise := merchandise + line.units * line.price;
    lead_days := greatest(lead_days,case when state.scenario='disruption' and p_supplier='NORTH'
      and line.sku='PAPER' then 21 else line.lead_days end);
    priced := priced || jsonb_build_array(jsonb_build_object('sku',line.sku,'units',line.units,'price',line.price));
  end loop;
  if merchandise < terms.minimum then raise exception 'Supplier minimum not met'; end if;
  shipping := case when merchandise < terms.free_shipping_at then terms.shipping else 0 end;
  if merchandise + terms.order_fee + shipping + (select coalesce(sum(total),0)
    from inventory.purchase_orders where run_id=p_run_id) > state.budget then raise exception 'Shared budget exceeded'; end if;

  insert into inventory.purchase_orders(run_id,supplier,request_key,request_lines,created_on,lead_days,merchandise,order_fee,shipping)
    values(p_run_id,p_supplier,p_request_key,normalized,state.today,lead_days,merchandise,terms.order_fee,shipping)
    returning * into existing;
  insert into inventory.po_lines(order_id,supplier,sku,units,unit_price)
    select existing.id,p_supplier,sku,units,price from jsonb_to_recordset(priced) as l(sku text,units integer,price numeric);
  return existing;
end $$;

create function public.inventory_send(p_run_id uuid,p_order_id uuid) returns inventory.purchase_orders
language plpgsql security invoker set search_path = ''
as $$
declare state inventory.demo_state; po inventory.purchase_orders;
begin
  state := inventory.lock_run(p_run_id);
  select * into po from inventory.purchase_orders where id=p_order_id and run_id=p_run_id;
  if not found then raise exception 'Unknown order for run'; end if;
  if po.status='draft' then
    update inventory.purchase_orders set status='sent',sent_on=state.today,due_on=state.today+lead_days
      where id=p_order_id returning * into po;
  end if;
  return po;
end $$;

create function public.inventory_log_decision(p_run_id uuid,p_rationale text) returns uuid
language plpgsql security invoker set search_path = ''
as $$
declare state inventory.demo_state; decision_id uuid;
begin
  state := inventory.lock_run(p_run_id);
  insert into inventory.agent_decisions(run_id,decision_on,rationale) values(p_run_id,state.today,p_rationale)
    returning id into decision_id;
  return decision_id;
end $$;

create function inventory.advance_clock(p_run_id uuid,p_days integer) returns date
language plpgsql security invoker set search_path = ''
as $$
declare result date;
begin
  perform inventory.lock_run(p_run_id);
  if p_days is null or p_days<=0 then raise exception 'Days must be positive'; end if;
  update inventory.demo_state set today=today+p_days where singleton returning today into result;
  return result;
end $$;

create function inventory.receive_due(p_run_id uuid) returns bigint
language plpgsql security invoker set search_path = ''
as $$
declare state inventory.demo_state; received bigint;
begin
  state := inventory.lock_run(p_run_id);
  with due as (
    update inventory.purchase_orders set status='received',received_on=state.today
    where run_id=p_run_id and status='sent' and due_on<=state.today returning id
  ), units as (
    select l.sku,sum(l.units) as units from due join inventory.po_lines l on l.order_id=due.id group by l.sku
  ), updated_stock as (
    update inventory.stock s set on_hand=s.on_hand+u.units from units u where s.sku=u.sku returning s.sku
  )
  select count(*) into received from due;
  return received;
end $$;

revoke all on function inventory.lock_run(uuid), inventory.advance_clock(uuid,integer), inventory.receive_due(uuid) from public, anon, authenticated, service_role;
grant execute on function inventory.lock_run(uuid) to service_role;
revoke all on function public.inventory_context(uuid), public.inventory_create_draft(uuid,uuid,text,jsonb),
  public.inventory_send(uuid,uuid), public.inventory_log_decision(uuid,text) from public, anon, authenticated, service_role;
grant execute on function public.inventory_context(uuid), public.inventory_create_draft(uuid,uuid,text,jsonb),
  public.inventory_send(uuid,uuid), public.inventory_log_decision(uuid,text) to service_role;
