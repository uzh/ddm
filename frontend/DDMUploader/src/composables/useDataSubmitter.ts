import JSZip from "jszip";
import {nextTick, ref, Ref} from "vue";
import {UploaderOutcome} from "@uploader/types/UploaderOutcome";
import {DonationManifest, PostData} from "@uploader/types/PostData";

export const MANIFEST_FILENAME = "data_donation.json";

/**
 * Returns the name of the file that holds the extracted data of a blueprint
 * within the ZIP archive sent to the server.
 */
export function getBlueprintDataFilename(blueprintId: number | string): string {
  return `blueprint_${blueprintId}.json`;
}

/**
 * Serializes a value to JSON and encodes it as UTF-8.
 *
 * The encoded bytes are passed to JSZip instead of a string, because JSZip
 * encodes strings in chunks of 16384 characters. If a chunk boundary falls
 * between the two UTF-16 surrogates of a character (e.g., an emoji), JSZip
 * encodes each surrogate on its own, which results in invalid UTF-8.
 */
function encodeJson(value: unknown): Uint8Array {
  return new TextEncoder().encode(JSON.stringify(value));
}

/**
 * Creates the compressed ZIP file that is sent to the server.
 *
 * The archive contains:
 * - "data_donation.json": Maps blueprint IDs to their consent and status.
 * - "blueprint_<ID>.json": One file per blueprint holding the extracted data as
 *   a JSON array.
 *
 * The extracted data is kept in separate files so that the server can encrypt
 * and store it as a stream, without having to parse it.
 *
 * @param data - The data to submit, mapped by blueprint ID
 * @returns A Blob containing the compressed ZIP file
 */
export async function createDonationZip(data: PostData): Promise<Blob> {
  const zip = new JSZip();
  const manifest: DonationManifest = {};

  for (const [blueprintId, blueprintData] of Object.entries(data)) {
    manifest[blueprintId] = {
      consent: blueprintData.consent,
      status: blueprintData.status
    };
    zip.file(getBlueprintDataFilename(blueprintId), encodeJson(blueprintData.extractedData));
  }
  zip.file(MANIFEST_FILENAME, encodeJson(manifest));

  return await zip.generateAsync({
    type: "blob",
    compression: "DEFLATE",
    compressionOptions: {level: 5}
  });
}

/**
 * Type of the log entry that is posted to the server if a submission fails.
 */
export const SUBMISSION_FAILED_LOG_TYPE = "SUBMISSION_FAILED";

/**
 * Delays (in ms) before the attempts to post the log entry of a failed
 * submission. The server may be restarting after a failure (e.g., after it ran
 * out of memory), so the entry is posted again if an attempt fails.
 */
export const DEFAULT_LOG_RETRY_DELAYS_MS = [0, 5000, 30000];

function sleep(ms: number): Promise<void> {
  return new Promise(resolve => setTimeout(resolve, ms));
}

/**
 * Maximum time (in ms) to wait for the browser to render the page before the
 * donation is prepared anyway. Browsers do not render hidden tabs, so without
 * this limit the submission would stall while the tab is in the background.
 */
export const MAX_RENDER_WAIT_MS = 100;

/**
 * Resolves once the browser has rendered the current state of the page.
 *
 * Preparing the donation (serializing, encoding and compressing the extracted
 * data) blocks the page, for several seconds with large donations. Waiting for
 * the page to be rendered first makes sure that the submission overlay is
 * visible during this time instead of the page appearing to be frozen.
 */
export async function waitForRender(): Promise<void> {
  await nextTick();  // Let Vue apply the pending changes to the DOM.
  await new Promise<void>(resolve => {
    setTimeout(resolve, MAX_RENDER_WAIT_MS);
    if (typeof requestAnimationFrame === "function") {
      // The callback runs right before the next rendering; the timeout set in
      // it fires once the rendering is completed.
      requestAnimationFrame(() => setTimeout(resolve, 0));
    }
  });
}

/**
 * Composable: useDataSubmitter
 *
 * Handles the preparation and submission of extracted blueprint data to the server.
 * Gathers data from all uploaders, compresses it into a ZIP file (see
 * createDonationZip), and submits it via a form POST request.
 *
 * Features:
 * - Collects data and consent information from all uploader outcomes
 * - Compresses data into a ZIP archive for efficient transfer
 * - Handles form submission and redirects
 * - Detects failed submissions: The server answers a processed submission with
 *   a redirect to the next step. Any other outcome (an error status, e.g. from
 *   a proxy after the server process crashed or timed out, or a network error)
 *   sets submissionFailed and is reported to the exception log of the server.
 *
 * @param uploaderOutcomes - Reactive reference to uploader outcomes containing extraction data
 * @param postUrl - Server endpoint URL for data submission
 * @param exceptionUrl - Server endpoint URL to which failed submissions are reported (optional)
 * @param logRetryDelaysMs - Delays before the attempts to report a failed submission
 *
 * @returns {Object} An object containing:
 *   - submitting: Reactive boolean indicating whether submission is in progress
 *   - submissionFailed: Reactive boolean indicating whether the last submission failed
 *   - submitDonation: Function to trigger the data submission process
 *
 * Usage:
 * ```
 * const { submitting, submissionFailed, submitDonation } = useDataSubmitter(
 *   uploaderOutcomes, '/api/submit', '/api/exceptions');
 *
 * // Show loading UI when submitting
 * watch(submitting, (value) => {
 *   showLoadingOverlay(value);
 * });
 *
 * // Trigger submission
 * submitDonation();
 * ```
 */
export function useDataSubmitter(
  uploaderOutcomes: Ref<Record<number, UploaderOutcome>>,
  postUrl: string,
  exceptionUrl: string | null = null,
  logRetryDelaysMs: number[] = DEFAULT_LOG_RETRY_DELAYS_MS
) {
  const submitting: Ref<boolean> = ref(false);
  const submissionFailed: Ref<boolean> = ref(false);

  /**
   * Gathers and formats data from all uploader outcomes for submission.
   *
   * Extracts data from each blueprint in each uploader, organizing it by
   * blueprint ID with associated consent and status information.
   * If consent for blueprint is false, extractedData is replaced with an empty array ([]).
   *
   * @returns A structured object mapping blueprint IDs to their data, consent, and status
   */
  function gatherPostData(): PostData {
    const postData: PostData = {};

    for (const uploader of Object.values(uploaderOutcomes.value)) {
      if (!uploader.extractionOutcome) continue;

      for (const blueprint of Object.values(uploader.extractionOutcome)) {
        let extractedData: any[] = [];
        if (uploader.consentMap[blueprint.blueprintId] === true) {
          extractedData = blueprint.extractedData;
        }

        postData[blueprint.blueprintId] = {
          consent: uploader.consentMap[blueprint.blueprintId],
          extractedData: extractedData,
          status: uploader.blueprintStates[blueprint.blueprintId].state
        }
      }
    }
    return postData;
  }

  /**
   * Reports a failed submission to the exception log of the server.
   *
   * The log entry is linked to the participant through the session. It does
   * not carry a date, so that the server records it with its own time.
   * Failed attempts are repeated, as the server may be restarting.
   */
  async function reportSubmissionFailure(message: string): Promise<void> {
    if (!exceptionUrl) return;

    for (const delay of logRetryDelaysMs) {
      if (delay > 0) await sleep(delay);
      try {
        const response = await fetch(exceptionUrl, {
          method: "POST",
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({
            'status_code': SUBMISSION_FAILED_LOG_TYPE,
            'message': message,
            'raised_by': 'client'
          }),
        });
        if (response.ok) return;
      } catch (error) {
        console.error("Could not report failed submission:", error);
      }
    }
  }

  /**
   * Submits the gathered data to the server.
   *
   * This function:
   * 1. Sets the submitting state to true and waits until the overlay is shown
   * 2. Gathers and formats the data from uploader outcomes
   * 3. Compresses the data into a ZIP file
   * 4. Appends the data to a form
   * 5. Submits the form to the server
   * 6. Follows the redirect of the server to the next step, or, if the server
   *    did not redirect, sets submissionFailed and reports the failure
   *
   * @returns A promise that resolves to true if submission was successful, false otherwise
   */
  async function submitDonation(): Promise<boolean> {
    // Show submission overlay.
    submitting.value = true;
    submissionFailed.value = false;
    await waitForRender();

    // Get data.
    const postData: PostData = gatherPostData();
    if (Object.keys(postData).length === 0) {
      console.warn("No data to submit");
      return false;
    }

    let failureMessage: string;
    let zipSize: string = "unknown";
    try {
      const dataBlob: Blob = await createDonationZip(postData);
      zipSize = `${(dataBlob.size / (1024 * 1024)).toFixed(1)} MiB`;

      // Add data to form.
      const formElement = document.getElementById("uploader-form") as HTMLFormElement | null;
      if (!formElement) {
        throw new Error("Form element not found");
      }
      const formData = new FormData(formElement);
      formData.append("post_data", dataBlob);

      // Send data to server
      const response = await fetch(postUrl, {
        method: "POST",
        body: formData,
      });

      // The server redirects to the next step once the donation is stored.
      if (response.redirected) {
        window.location.href = response.url;
        return true;
      }
      failureMessage = (
        "The data donation could not be submitted: The server responded with " +
        `status ${response.status} ${response.statusText}`.trim() + "."
      );
    } catch (error) {
      console.error("Error during data submission to server:", error);
      failureMessage = `The data donation could not be submitted: ${error}.`;
    } finally {
      submitting.value = false;
    }

    submissionFailed.value = true;
    void reportSubmissionFailure(`${failureMessage} Size of the submitted ZIP file: ${zipSize}.`);
    return false;
  }

  return {
    submitting,
    submissionFailed,
    submitDonation
  }
}
