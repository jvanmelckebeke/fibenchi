import { RepoSecret, secretTemplate } from "@iac/components/secrets";
import { WebService } from "@iac/components/webservice";

// The database was initialised with this password, so it is taken over, not generated.
const password = new RepoSecret("db", { adopt: { path: "wstation/finance", field: "fibenchi_postgres_password" } });

const database = {
  POSTGRES_DB: "fibenchi",
  POSTGRES_USER: "fibenchi",
  POSTGRES_PASSWORD: password,
};

new WebService("fibenchi", {
  image: { build: "lab/fibenchi" },
  machine: "wstation",
  host: "fibenchi.wstation.jarivm.be",
  port: 8000,
  // No login: only the tailnet and LAN reach it.
  auth: false,
  tracking: { rrweb: { enabled: true, canvas: true } },
  user: "appuser",
  resources: { limits: { cpus: "1.0", memory: "1.5G" }, reservations: { memory: "128M" } },
  healthcheck: ["CMD-SHELL", "python -c \"import urllib.request; urllib.request.urlopen('http://localhost:8000/api/health')\""],
  healthTiming: { interval: "30s", timeout: "10s", retries: 3, startPeriod: "30s" },
  env: {
    ...database,
    DATABASE_URL: secretTemplate`postgresql+asyncpg://fibenchi:${password}@fibenchi-db:5432/fibenchi`,
    REFRESH_CRON: "0 23 * * *",
  },
  sidecars: {
    db: {
      image: { pin: "postgres" },
      env: database,
      // 70 is postgres in the alpine image.
      volumes: [{ host: "/mnt/disks/nvme1/static/fibenchi-postgres", path: "/var/lib/postgresql/data", owner: "70:70" }],
      healthcheck: ["CMD-SHELL", "pg_isready -U fibenchi -d fibenchi"],
      resources: { limits: { cpus: "0.5", memory: "1G" }, reservations: { memory: "64M" } },
      backup: {
        postgres: { database: "fibenchi", user: "fibenchi" },
        "/var/lib/postgresql/data": { skip: "backed up as the dump of the database fibenchi" },
      },
    },
  },
}, { dependsOn: [password] });
