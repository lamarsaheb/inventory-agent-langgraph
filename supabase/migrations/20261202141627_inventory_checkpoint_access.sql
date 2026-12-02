-- Grant this group only to a trusted direct database login used by the saver.
create role inventory_checkpoint_writer nologin;
grant usage on schema inventory_checkpoints to inventory_checkpoint_writer;
grant select on inventory_checkpoints.checkpoint_migrations to inventory_checkpoint_writer;
grant select, insert, update, delete on inventory_checkpoints.checkpoints,
  inventory_checkpoints.checkpoint_blobs, inventory_checkpoints.checkpoint_writes
  to inventory_checkpoint_writer;

create policy checkpoint_versions on inventory_checkpoints.checkpoint_migrations
  for select to inventory_checkpoint_writer using (true);
create policy checkpoint_writer on inventory_checkpoints.checkpoints
  to inventory_checkpoint_writer using (true) with check (true);
create policy checkpoint_writer on inventory_checkpoints.checkpoint_blobs
  to inventory_checkpoint_writer using (true) with check (true);
create policy checkpoint_writer on inventory_checkpoints.checkpoint_writes
  to inventory_checkpoint_writer using (true) with check (true);
