# Project Roadmap


*last updated 12/16/26*


### things that are considered mostly finished/stable

*any issues in these are high a priority to fix*

- compute space core
- service interface
- catalog + current apps in catalog
- basic managed spaces platform
- public landing page, with public docs, and a clear onboarding flow for selfhost or managed
- reasonably good docs
- S3 for backup and archive backend, auto-setup for managed instances
- have a free tier in our managed service, with limited memory and auto-suspending of apps or the whole space
- signed prebuilt app images with tagged releases, and automatic app + instance updates

### things being worked on / polished up now:

- even easier self-hosted onboarding
- ARM support + ARM VM builds

### roadmap (likely to happen, in no particular order):

- add Cloud in a Bottle platform support for notifications (similar to how smartphones aggregate notifications from apps in one place)
- get notifications working in our community chat app
- have email addresses (capable of send and receive) auto-setup in new spaces
- share apps with others via email address (with email magic link auth)
- support LLM inference apps on linux nvidia GPU machines and macbooks. need a permission to pass through the GPU somehow.
- add opt-in managed services, to make onboarding easier/faster/more convenient
  - IP tunnels, for easier setup of self-hosted instances without a static IPv4
- make it run well + install super easily on raspberry pis (even with limited memory).
- create polished coding apps (VS code, claude code, imbue sculptor, imbue minds, etc)
- create or find+package many more great apps!

### roadmap (speculative):

- add an "inspirations" catalog channel - for apps that aren't as polished/serious but still cool to share
- platform support for peering between multiple compute spaces owned by a single user, where they appear to the user as one unified space. to allow higher availability or other features

