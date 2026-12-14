import { authenticateWithEmail, authenticateWithProvider } from "./firebase-auth.js";

let registration;

export async function showDeviceSignIn(panel, { allowSignUp = false, focus = false } = {}) {
  const form = panel.querySelector("sneat-sign-in");
  const status = panel.querySelector("[data-sign-in-status]");
  try {
    registration ??= import("./vendor/sneat-sign-in/main.js").then(({ defineSneatSignIn }) => defineSneatSignIn());
    await registration;
    if (!form.actions) {
      form.labels = {
        signIn: "Sign in with email",
        accountExists: "That email is already registered. Sign in instead.",
        ...(allowSignUp
          ? {
              createAccount: "Create a Sneat Co. account instead",
              signUp: "Create Sneat Co. account",
              backToSignIn: "Sign in to an existing account",
            }
          : {}),
      };
      form.actions = {
        signInWithProvider: authenticateWithProvider,
        signInWithEmail: (email, password) => authenticateWithEmail(email, password),
        ...(allowSignUp
          ? { signUpWithEmail: (email, password) => authenticateWithEmail(email, password, true) }
          : {}),
      };
    }
    status.hidden = true;
    if (focus && !panel.hidden) form.focus({ preventScroll: true });
  } catch {
    status.textContent = "Couldn’t load sign-in. Reload this page and try again.";
  }
}
