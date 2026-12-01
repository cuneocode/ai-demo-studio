import type { Tour } from "../../app/guide/types";

export const transactionTour: Tour = {
  id: "transaction-llm",
  useCaseId: "transaction-llm",
  title: "Transaction Intelligence",
  label: "Illustrative prototype · no live service",
  steps: [
    {
      id: "transaction.queue", kind: "observe", story: true, targets: ["kyc.queue"],
      title: "Review the transaction queue",
      body: "The example queue shows three kinds of work: resolving a beneficiary, confirming a merchant category, and reviewing a payment’s purpose.",
    },
    {
      id: "transaction.exception", kind: "observe", story: true, targets: ["kyc.workbench"],
      title: "Inspect the unresolved beneficiary",
      body: "The payment description names a supplier that does not match the beneficiary record. The workbench shows the source records an operations analyst would review.",
    },
    {
      id: "transaction.route", kind: "act", story: true, targets: ["transaction.route"],
      title: "Route the exception to operations",
      body: "Select Route to operations to see the example handoff with its source records attached.",
      waitFor: { anchor: "transaction.outcome" },
    },
  ],
};
