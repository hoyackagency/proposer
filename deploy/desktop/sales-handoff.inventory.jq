# Apply to the desktop inventory before rendering an enabled Sales handoff.
if ([.services[] | select(.name == "proposer-backend" and .folder == "/apps/proposer")] | length) != 1 then
  error("Expected exactly one desktop Proposer backend")
else
  (.services[] | select(.name == "proposer-backend") | .secrets.SALES_FUNNEL_HUB_SIGNING_SECRET) = "sales_funnel_hub_signing_secret"
end
