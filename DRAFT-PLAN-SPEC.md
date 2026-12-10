Design and build a backend service that sends one plain-text message to every email address in
an uploaded CSV, lets the client track progress, and tells the client when it's done.
Think of it as a tiny version of a bulk email product. The client is a browser-based web app: a user
uploads the CSV and types the message there, and the app calls your API.

Items to cover
1. Takes a list of emails (in CSV format) and a simple text (which, as a client of the API, wants to send out to all the emails in the list provided).
2. Client should be able to track the progress of the task
3. Client should be notified upon the completion of the task
