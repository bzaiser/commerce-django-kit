from django.dispatch import Signal

# Sent after fulfill_order() creates ProductionJobs, TrackedUnits and ProductionBundles for an Order.
# Keyword arguments: order, units, jobs, bundles
fulfillment_units_created = Signal()
