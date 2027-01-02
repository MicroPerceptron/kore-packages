# Packages for Kore

What `sys::pkg.ctl install <name>` finds, and how it gets there. Each package
is described here, built from its public source by this repository's own jobs,
looked at by a person, signed, and put out as a release. The design is
`res/PACKAGE_REPOSITORY.md` in Kore.

**What being here means:** we know who published it, we built it from the source
it names, and a person read what it asks for. It doesn't mean it is safe. Nothing
here is granted anything by being here: the person who installs it decides.

## Status: bootstrap

The registry starts empty. Publishing and automated PR reports are disabled
until maintainers finish the setup below. The public recipes and build helper
are available, but the packer, verifier and trial image still come from a
pinned private Kore release. This is not a standalone Kore SDK or an active
signed package service yet.

The files in this repository, including package descriptions and registry
workflows, are licensed under the [MIT License](LICENSE). Each application and
its dependencies retain their own licenses. This does not license the separate
Kore source, binaries, firmware, or signing keys.

## Publish an application

Open a pull request that adds two files.

`publishers/<you>.toml`, once:

```toml
name = "Acme Software"          # what people see
domain = "acme.example"         # optional, and then
proved = "2026-12-29: a TXT record at _kore.acme.example"
```

`packages/<name>/package.toml`:

```toml
name = "notes"                  # as it is installed and started
version = "1.2.0"
publisher = "acme"
licence = "MIT"

[source]                        # public, and one commit
git = "https://github.com/acme/notes"
commit = "0123456789abcdef0123456789abcdef01234567"

[build]
with = "cargo-wasm"             # the only builder there is for others

[[module]]
word = "notes"                  # the binary of that name
app = "app.toml"                # its name, icon and window, in your source
asks = { net = "syncs with the server you name" }
```

`asks` is every capability the module uses, and why, in words for the person who
decides. The report compares it with what the module imports.

The check builds your source twice, on two machines with no network, and the
two have to be the same byte for byte. A comment then says what your change
would publish. After it is merged it is built again from the start, tried on
Kore, and signed once a reviewer has read that report.

**A version never changes.** A new one needs a new `version`. A name belongs to
whoever published it first.

**Something wrong with a version that is out?** Add it to `recalls.toml`:

```toml
[[recall]]
name = "notes"
version = "1.2.0"               # this and everything before it
word = "flawed"                 # or "harmful"
why = "loses the last line of a note"
```

A flawed version is no longer offered. A harmful one is also stopped where it is
installed, and loses what it was granted. It goes out as soon as it is merged,
and waits for no build.

## Review a release

A run of **Release** stops at each package and asks for an approval. Read the
package's report in the run's summary first. It says **Look closely** when
something isn't as it usually is. Approve what you would tell a friend to
install, and only with a reason to believe each line of `asks`.

What gets signed is the package the report was made of. A refusal holds back
nothing else, and the next run asks again.

## What does what

| | |
| --- | --- |
| `check.yml` | Checks tracked workflow references and builds what a pull request changes; runs other people's code and holds nothing |
| `report.yml` | Says on the pull request what it would publish |
| `release.yml` | Builds, reports, signs and publishes everything here that isn't out |
| `weekly.yml` | Fetches everything the list names, and accounts for every signature |
| `kore.env` | Which release of Kore's tools does it, and the digests of its two files |
| `tools/pkg_build.py` | A copy of Kore's. The jobs stop if it is another |
| `keys/` | What Kore's root keys say each signing key may sign |
| branch `published` | The newest list, and a line for each signature ever made |

## Set it up

Once, in this order: what guards a key comes before the key. Nothing is signed
before the last step.

1. **These files.** `tools/kore-packages` in Kore is everything here but one
   file: `tools/pkg_build.py`, which is Kore's `tools/pkg_build.py`. Say
   `[skip ci]` in the commit, and turn **Release** and **Weekly** off under
   *Actions*. Both would fail until the last step. Leave the repository variables
   `KORE_PACKAGE_REPORTS_READY` and `KORE_PACKAGE_RELEASE_READY` unset. Even if
   a workflow is accidentally enabled, the jobs that fetch private tools or
   sign and publish are skipped until their corresponding variable is `true`.

2. **The list's branch.** From an empty folder:

   ```bash
   git init -b published && touch index signed.jsonl && git add . && git commit -m 'No list yet [skip ci]' && git push git@github.com:MicroPerceptron/kore-packages.git published
   ```

3. **Make it public.** Machines download from it without signing in. Review all
   branches, tags, history, releases, Actions artifacts and inherited secrets
   first. If an organization rule prohibits public visibility, arrange the
   narrow repository exemption rather than relaxing the organization rule.
   On most plans GitHub also has no required reviewers in a private repository,
   and ignores those it was given.

4. **Who is asked.** The team `kore-packages`, with write access. `CODEOWNERS`
   names it.

5. **Rules.** For `main`: pull requests only, approved by an owner
   (`CODEOWNERS`), with the check `checked` passed. For `published`: no deletion
   and no forced push. In *Actions*: read-only tokens unless a job says more,
   and an approval for every outside contributor's run. Under *Releases*:
   immutable releases, so that nothing that is out can be changed. Verify the
   actual effective rules: a general approving review is not a code-owner
   requirement, and an unconfigured status check is not a required check.

6. **Three environments**, each for the branch `main` only, with administrators
   not allowed to pass over its rules. They come before the keys, since a job
   that names an environment nobody has made makes it, with no rules. The
   variables wait for step 9:

   | Environment | Variables | Reviewers |
   | --- | --- | --- |
   | `applications` | `AWS_ROLE_NAME`, `AWS_KEY_NAME` | Two or more people, one of whom approves. No one approves a run they started |
   | `list` | `AWS_ROLE_NAME`, `AWS_KEY_NAME` | None: a recall waits for nobody |
   | `audit` | `AWS_ROLE_NAME`, `AWS_KEY_NAMES` | None |

   One more goes in `MicroPerceptron/kore`, for the key that signs what Micro
   Perceptron publishes: `system-packages`, for the branch `main` only and with
   administrators not allowed to pass over its rules. `aws.yaml` lets a job in it
   use that key, so it too comes first. Kore is private, where most plans have no
   required reviewers. There a release is approved with the pull request that
   names it.

7. **Kore's tools.** The private repository `MicroPerceptron/kore-package-tools`,
   with a README and nothing else: its releases are what these jobs have of Kore,
   which is what packs, signs and tries a package, and none of its source but the
   files those read. A fine-grained token for it alone, with *Contents: read and
   write*, is the secret `PACKAGE_TOOLS_TOKEN` in `MicroPerceptron/kore`. Then run
   **Package tools** there: its summary ends with the three lines of `kore.env`.

8. **A token that reads them**, as the repository secret `TOOLS_READ_TOKEN` here:
   a fine-grained one for `MicroPerceptron/kore-package-tools` alone, with
   *Contents: read* and nothing else. The job that tries an untrusted package has
   it for one step, and no job that builds one has it at all. What Micro Perceptron
   publishes is taken from there too, signed.

9. **The keys.** `aws.yaml` makes them, with a role for each, in an AWS account
   that holds nothing else. Whoever administers that account can let themselves
   sign. In an organization that is a member account, never the management
   account. The template needs what
   GitHub calls this repository in a token (`PackagesSubject`), which this shows:

   ```bash
   gh api repos/MicroPerceptron/kore-packages --jq '"repo:\(.owner.login)@\(.owner.id)/\(.name)@\(.id)"'
   ```

   Then the account's number, as the repository secret `AWS_ACCOUNT`, and the
   variables of step 6. Anyone can read what these jobs print, so no variable has
   the number in it: `AWS_ROLE_NAME` is what the role's ARN has after `role/`, and
   `AWS_KEY_NAME` what the key's has after `key/`. `AWS_KEY_NAMES` is
   `<key's name>=<key id>` for `applications` and `list`, with a space between.
   `tools/pkg_sign.py` in Kore prints a key's id. `AWS_REGION` is a variable of the
   whole repository.

10. **The ceremony** (`res/PKG_DISTRIBUTION.md` §4.2 in Kore). The root keys say
    what each of the three keys may sign. `applications.chain`, `list.chain` and
    `system.chain` go in `keys/`, by a pull request. No two have the same serial.
    Kore has to be built with the root keys and `kore.env` moved to that Kore's
    tools before anything is signed: `--pinned` in the jobs means those roots and
    no others.

11. **Review public workflow outputs before turning them on.** Actions logs,
    artifacts and PR reports in this repository may be public. Run the pack,
    report and trial pipeline with synthetic inputs in a private test context
    first. Do not expose Kore source, private image contents, credentials or
    internal diagnostics through them. The trial uploads its structured receipt
    by default; full screenshots and serial log are omitted unless the repository
    variable `KORE_PUBLIC_TRIAL_DIAGNOSTICS` is explicitly `true` and the output
    has been reviewed for public disclosure. Only after the respective checks,
    set `KORE_PACKAGE_REPORTS_READY=true` for PR reports and
    `KORE_PACKAGE_RELEASE_READY=true` for signing and publication, then turn
    **Release** and **Weekly** on.
