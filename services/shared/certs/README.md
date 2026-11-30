# RDS CA bundle

`global-bundle.pem` is the Amazon RDS global certificate bundle: every RDS root and intermediate CA, for all Regions. The api and the worker connect to Postgres with `sslmode=verify-full` and `sslrootcert` set to this file (the `DB_SSL_ROOT_CERT` setting), so they check both the server certificate and its host name.

- Source: https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem (see [Using SSL/TLS to encrypt a connection to a DB instance](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/UsingWithRDS.SSL.html)).
- Fetched: 2026-11-30, sha256 `90a6f1a7978a1b1b096dca6c57511ca48d3b8cf052f8e704baf358f34ea2f21b`.

To refresh it (when AWS adds or rotates a CA, or before the instance's CA changes), download it again, check that it holds only PEM certificates, update the date and hash above, and rebuild both images:

```sh
curl -fsS --max-time 30 -o services/shared/certs/global-bundle.pem \
  https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem
shasum -a 256 services/shared/certs/global-bundle.pem
```
