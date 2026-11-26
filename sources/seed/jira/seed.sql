-- Mock Jira Cloud: one project (PROD) visible to Engineering and Product.
CREATE TABLE project (key TEXT PRIMARY KEY, name TEXT, permission_groups TEXT);
CREATE TABLE issue (
  key TEXT PRIMARY KEY, project TEXT, issue_type TEXT, summary TEXT, description TEXT,
  status TEXT, priority TEXT, labels TEXT, updated TEXT
);
INSERT INTO project VALUES ('PROD', 'Product Platform', 'jira-engineering,jira-product');
INSERT INTO issue VALUES
 ('PROD-311','PROD','Epic','SAML/OIDC federation','Support enterprise identity providers via SAML 2.0 and OIDC.','Backlog','P3','identity,acme','2026-10-30T10:00:00Z'),
 ('PROD-298','PROD','Epic','Dark mode','Theme support across web app.','In Progress','P1','ui','2026-11-10T09:00:00Z'),
 ('PROD-305','PROD','Epic','CSV catalogue importer','Bulk import of store catalogues from CSV files.','Backlog','P4','import','2026-09-12T15:00:00Z');
