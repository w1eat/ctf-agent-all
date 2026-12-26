---
title: Resolve JNI_OnLoad registered methods before trusting exported JNI symbols
source_challenge: YJS5_Python_Native_1
verification_status: pending
---

Keywords: Android reverse, APK, JNI_OnLoad, RegisterNatives, dynamic
registration, relocation, function-pointer resolution, JNI export, decoy
function.

## Applicability and prerequisites

Use this workflow when an Android native library contains a method export with
the conventional `Java_...` name, but Java may actually call a function installed
by `JNI_OnLoad` and `RegisterNatives`. The two paths can have different behavior.
Prerequisites are the APK or extracted native library, relocation metadata, and
the Java class/method signature that reaches the native method.

## General method

1. Identify the library loaded by the Java class and inspect its `JNI_OnLoad`
   export. Look for calls that obtain the VM environment, resolve the Java class,
   and pass a native-method table to `RegisterNatives`.
2. Locate the native-method table and follow the function pointer relocation
   rather than stopping at a same-named exported `Java_...` symbol. On ELF, a
   relocation such as `R_X86_64_64` or the architecture-equivalent relocation
   binds the table entry to the actual symbol address.
3. Confirm registration success at runtime when possible. A registration attempt
   does not prove that the Java method was rebound.
4. Disassemble the registered function and reconstruct how the JNI string
   parameter is read. Check the exact JNI interface offsets used for UTF-length,
   UTF-character access, and array access.
5. If full application execution is unavailable, emulate the registered function
   in a container with a fake JNI environment. Implement only the required
   interface entries and preserve the JNI function-table ABI. Bind the result to
   the supplied library hash.
6. Validate the recovered value against the effective checker and at least two
   close negative inputs. Do not validate only against the exported look-alike.

## Evidence from this run

The supplied Android library exposed a conventional JNI method symbol, but its
`JNI_OnLoad` relocation selected a different registered function. Following the
exported symbol produced a plausible but incorrect checker path. Following the
registration relocation, reversing its reversible state transform, and emulating
the registered method produced an exact pass while close variants failed.

Run identifier:
`yjs5-python-native-20261114-01`.

Local artifacts:

- Registered-method emulator and inversion code in the coordinator workspace.
- Separate independent verifier script and evidence report in the `verify2`
  workspace.
- Both local checkers pass the exact candidate; the platform was not submitted,
  so platform acceptance remains unconfirmed.

## Limitations

- Dynamic registration may fail because of class-name or signature mismatch.
- An exported JNI function is not automatically a decoy; registration must be
  established from the actual `JNI_OnLoad` path.
- Relocation encodings, pointer authentication, packed libraries, and modified
  runtimes can require architecture-specific handling.
- A fake JNI environment must implement the correct interface-table ABI and input
  encoding. A harness error can produce a convincing false negative or positive.

## Related knowledge

- Local card `local:f9584ae1e340efa44e471d2c`, Android Native layered crypto and
  verification.
