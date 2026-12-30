# Packages for Kore

What `sys::pkg.ctl install <name>` finds, and how it gets there. Each package
is described here, built from its public source by this repository's own jobs,
looked at by a person, signed, and put out as a release. The design is
`res/PACKAGE_REPOSITORY.md` in Kore.

**What being here means:** we know who published it, we built it from the source
it names, and a person read what it asks for. It doesn't mean it is safe. Nothing
here is granted anything by being here: the person who installs it decides.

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
with = "cargo-wasm"             # the only builder so far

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
| `check.yml` | Builds what a pull request changes. Runs other people's code and holds nothing |
| `report.yml` | Says on the pull request what it would publish |
| `release.yml` | Builds, reports, signs and publishes everything here that isn't out |
| `weekly.yml` | Fetches everything the list names, and accounts for every signature |
| `kore.env` | The commit of Kore whose tools do it, and the digests of those tools |
| `tools/pkg_build.py` | A copy of Kore's. The jobs stop if it is another |
| `keys/` | What Kore's root keys say each signing key may sign |
| branch `published` | The newest list, and a line for each signature ever made |

## Set it up

Once, in this order: what guards a key comes before the key. Nothing is signed
before the last step.

1. **These files.** `tools/kore-packages` in Kore is everything here but one
   file: `tools/pkg_build.py`, which is Kore's `tools/pkg_build.py`. Say
   `[skip ci]` in the commit, and turn **Release** and **Weekly** off under
   *Actions*. Both would fail until the last step.

2. **The list's branch.** From an empty folder:

   ```bash
   git init -b published && touch index signed.jsonl && git add . && git commit -m 'No list yet [skip ci]' && git push git@github.com:MicroPerceptron/kore-packages.git published
   ```

3. **Make it public.** Machines download from it without signing in. On most
   plans GitHub also has no required reviewers in a private repository, and
   ignores those it was given.

4. **Who is asked.** The team `kore-packages`, with write access. `CODEOWNERS`
   names it.

5. **Rules.** For `main`: pull requests only, approved by an owner
   (`CODEOWNERS`), with the check `checked` passed. For `published`: no deletion
   and no forced push. In *Actions*: read-only tokens unless a job says more,
   and an approval for every outside contributor's run. Under *Releases*:
   immutable releases, so that nothing that is out can be changed.

6. **Three environments**, each for the branch `main` only, with administrators
   not allowed to pass over its rules. They come before the keys, since a job
   that names an environment nobody has made makes it, with no rules. The
   variables wait for step 9:

   | Environment | Variables | Reviewers |
   | --- | --- | --- |
   | `applications` | `AWS_ROLE`, `AWS_KEY` | Two or more people, one of whom approves. No one approves a run they started |
   | `list` | `AWS_ROLE`, `AWS_KEY` | None: a recall waits for nobody |
   | `audit` | `AWS_ROLE`, `AWS_KEYS` | None |

7. **Kore's tools.** Run **Package tools** in `MicroPerceptron/kore`. Its summary
   ends with the four lines of `kore.env`.

8. **A token that reads Kore**, as the repository secret `KORE_READ_TOKEN`: a
   fine-grained one for `MicroPerceptron/kore` alone, with *Contents: read* and
   nothing else. The job that tries an untrusted package has it for one step,
   and no job that builds one has it at all.

9. **The keys.** `aws.yaml` makes them, with a role for each. It needs what
   GitHub calls this repository in a token (`PackagesSubject`), which this shows:

   ```bash
   gh api repos/MicroPerceptron/kore-packages --jq '"repo:\(.owner.login)@\(.owner.id)/\(.name)@\(.id)"'
   ```

   Then the variables of step 6. `AWS_KEYS` is `<key's ARN>=<key id>` for
   `applications` and `list`, with a space between. `tools/pkg_sign.py` in Kore
   prints a key's id. `AWS_REGION` is a variable of the whole repository.

10. **The ceremony** (`res/PKG_DISTRIBUTION.md` §4.2 in Kore). The root keys say
    what each of the three keys may sign. `applications.chain` and `list.chain` go
    in `keys/`, by a pull request. Kore has to be built with the root keys and
    `kore.env` moved to that commit before anything is signed: `--pinned` in the
    jobs means those roots and no others. Then turn **Release** and **Weekly** on.
