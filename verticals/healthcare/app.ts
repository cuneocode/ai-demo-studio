import type { AppDefinition } from "../../config/app-contract.ts";

export const app = {
  "id": "healthcare",
  "name": "Healthcare",
  "shortName": "Healthcare",
  "description": "Healthcare workflows and operational coordination.",
  "iconKey": "HeartPulse",
  "categories": [{"id": "patient-access", "label": "Patient access", "iconKey": "HeartPulse"}],
  "catalog": [{"demoId": "patient-access", "categoryId": "patient-access", "featured": true}],
  "defaultStory": [],
  "context": null,
  "storyId": null
} satisfies AppDefinition;
