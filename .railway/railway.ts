// Manage the backend only. Railway retains the database, volume and variables.
import { defineRailway, github, project, service } from "railway/iac";

export const partial = "chat-resume";

// Preserve the backend's build, health checks and failure recovery.
export default defineRailway(() => {
  const chatResume = service("chat-resume", {
    source: github("849261680/chat-resume", { branch: "main", checkSuites: false, rootDirectory: "/backend" }),
    build: { buildEnvironment: "V3", builder: "NIXPACKS" },
    deploy: { restartPolicyType: "ON_FAILURE" },
    healthcheck: "/health",
    healthcheckTimeout: 10000,
    replicas: { "asia-southeast1-eqsg3a": 1 },
  });

  return project("chat-resume-backend", {
    variables: { managed: false },
    resources: [chatResume],
  });
});
