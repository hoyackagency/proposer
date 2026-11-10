# Synthetic software-development discovery

Acme Field Service (synthetic) needs a small job-coordination web application. Dispatchers currently enter each job in a spreadsheet and then enter the same details in a shared calendar. The operations lead wants one validated job record to drive scheduling and customer notifications.

A dispatcher must be able to create a job with a customer and site, save it, and receive a unique job ID. Every job belongs to one customer. After a job is confirmed, the system must send the scheduled time to the customer through the existing HTTPS notification provider. A confirmed job sends one notification.

The job editor must work with a keyboard and collapse to one column on a phone. Only dispatchers may edit jobs. The application stores dispatcher accounts and jobs, and each dispatcher owns their jobs. Job history is retained for seven years. Existing jobs are backfilled before dispatcher ownership becomes required.

The operations lead is the acceptance authority. Accounting migration is excluded. No uptime target was supplied, so availability remains a review item rather than a commitment. Story-point rates are planning judgments supported by comparable task notes; they are not a universal hours conversion.
