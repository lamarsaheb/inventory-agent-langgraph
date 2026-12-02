create schema inventory;
revoke all on schema inventory from public, anon, authenticated;
grant usage on schema inventory to service_role;

create table inventory.suppliers (
  supplier text primary key, name text not null,
  minimum numeric(12,2) not null check (minimum >= 0),
  order_fee numeric(12,2) not null check (order_fee >= 0),
  shipping numeric(12,2) not null check (shipping >= 0),
  free_shipping_at numeric(12,2) not null check (free_shipping_at >= 0)
);
create table inventory.products (
  sku text primary key, name text not null, unit text not null,
  daily_demand integer not null check (daily_demand >= 0),
  safety_stock integer not null check (safety_stock >= 0),
  cumulative_cap integer not null check (cumulative_cap > 0)
);
create table inventory.supplier_products (
  supplier text references inventory.suppliers, sku text references inventory.products,
  unit_price numeric(12,2) not null check (unit_price >= 0),
  lead_days integer not null check (lead_days > 0),
  pack integer not null check (pack > 0),
  moq integer not null check (moq > 0),
  primary key (supplier, sku)
);
create index on inventory.supplier_products (sku);
create table inventory.price_breaks (
  supplier text, sku text, minimum_units integer check (minimum_units > 0),
  unit_price numeric(12,2) not null check (unit_price >= 0),
  primary key (supplier, sku, minimum_units),
  foreign key (supplier, sku) references inventory.supplier_products
);
create table inventory.stock (
  sku text primary key references inventory.products,
  on_hand integer not null check (on_hand >= 0)
);
create table inventory.sales_history (
  sku text references inventory.products, sale_date date,
  units integer not null check (units >= 0), annotation text,
  primary key (sku, sale_date)
);
create table inventory.supplier_messages (
  scenario text primary key check (scenario in ('disruption','anomaly','consolidation','budget','injection')),
  supplier text not null references inventory.suppliers,
  message text not null
);
create index on inventory.supplier_messages (supplier);
create table inventory.demo_state (
  singleton boolean primary key default true check (singleton),
  run_id uuid unique not null default gen_random_uuid(),
  scenario text not null check (scenario in ('disruption','anomaly','consolidation','budget','injection')),
  today date not null, deadline date not null,
  currency text not null check (currency = 'USD'),
  budget numeric(12,2) not null check (budget = 20000),
  active_skus text[] not null check (cardinality(active_skus) > 0)
);
create table inventory.purchase_orders (
  id uuid primary key default gen_random_uuid(),
  run_id uuid not null references inventory.demo_state(run_id),
  supplier text not null references inventory.suppliers,
  request_key uuid not null, request_lines jsonb not null,
  status text not null default 'draft' check (status in ('draft','sent','received')),
  created_on date not null, sent_on date, received_on date, due_on date,
  lead_days integer not null check (lead_days > 0),
  merchandise numeric(12,2) not null check (merchandise >= 0),
  order_fee numeric(12,2) not null check (order_fee >= 0),
  shipping numeric(12,2) not null check (shipping >= 0),
  total numeric(12,2) generated always as (merchandise + order_fee + shipping) stored,
  unique (run_id, request_key), unique (id, supplier),
  check ((status = 'draft' and sent_on is null and due_on is null and received_on is null)
      or (status = 'sent' and sent_on is not null and due_on = sent_on + lead_days and due_on is not null and received_on is null)
      or (status = 'received' and sent_on is not null and due_on = sent_on + lead_days and due_on is not null and received_on is not null and received_on >= due_on))
);
create index on inventory.purchase_orders (supplier);
create index on inventory.purchase_orders (run_id, due_on) where status = 'sent';
create table inventory.po_lines (
  order_id uuid, supplier text not null, sku text,
  units integer not null check (units > 0),
  unit_price numeric(12,2) not null check (unit_price >= 0),
  primary key (order_id, sku),
  foreign key (order_id, supplier) references inventory.purchase_orders(id, supplier) on delete cascade,
  foreign key (supplier, sku) references inventory.supplier_products
);
create index on inventory.po_lines (supplier, sku);
create index on inventory.po_lines (sku);
create table inventory.agent_decisions (
  id uuid primary key default gen_random_uuid(),
  run_id uuid not null references inventory.demo_state(run_id),
  decision_on date not null, rationale text not null check (length(rationale) between 1 and 4000)
);
create index on inventory.agent_decisions (run_id);

do $$
declare item record;
begin
  for item in select tablename from pg_tables where schemaname = 'inventory' loop
    execute format('alter table inventory.%I enable row level security', item.tablename);
    execute format('create policy service_only on inventory.%I to service_role using (true) with check (true)', item.tablename);
  end loop;
end $$;
revoke all on all tables in schema inventory from public, anon, authenticated;
grant select, insert, update, delete on all tables in schema inventory to service_role;
