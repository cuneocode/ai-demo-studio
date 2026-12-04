import type { AppDefinition } from "../../config/app-contract.ts";

export const app = {
  "id": "public-sector",
  "name": "Public Sector",
  "shortName": "Public Sector",
  "description": "Public sector service and administration workflows.",
  "iconKey": "Building2",
  "categories": [{ "id": "resident-services", "label": "Driver and vehicle services", "iconKey": "Building2" }],
  "catalog": [{ "demoId": "constituent-services", "categoryId": "resident-services", "featured": true }],
  "defaultStory": [],
  "context": null,
  "storyId": null
} satisfies AppDefinition;
