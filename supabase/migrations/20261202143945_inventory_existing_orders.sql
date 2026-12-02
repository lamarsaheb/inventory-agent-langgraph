create or replace function public.inventory_context(p_run_id uuid) returns jsonb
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
    'scheduled_receipts', (select coalesce(jsonb_agg(to_jsonb(r) order by r.due_on, r.sku), '[]'::jsonb)
      from (select po.due_on, pl.sku, sum(pl.units) as units
        from inventory.purchase_orders po join inventory.po_lines pl on pl.order_id=po.id
        where po.run_id=p_run_id and po.status='sent' and pl.sku=any(state.active_skus)
        group by po.due_on,pl.sku) r),
    'existing_orders', (select coalesce(jsonb_agg(jsonb_build_object(
      'id', po.id, 'supplier', po.supplier, 'status', po.status, 'lines', po.request_lines,
      'total', po.total::text, 'due_on', po.due_on) order by po.supplier, po.created_on, po.id), '[]'::jsonb)
      from inventory.purchase_orders po where po.run_id=p_run_id),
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
