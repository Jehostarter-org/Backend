from django.urls import path

from . import views

urlpatterns = [
    path('me/', views.MyVerificationView.as_view(), name='kyc_me'),
    path('documents/', views.UploadDocumentView.as_view(), name='kyc_upload'),
    path('documents/<str:pk>/', views.DeleteDocumentView.as_view(), name='kyc_document'),
    path('submit/', views.SubmitVerificationView.as_view(), name='kyc_submit'),
    path('queue/', views.ReviewQueueView.as_view(), name='kyc_queue'),
    path('queue/counts/', views.ReviewCountsView.as_view(), name='kyc_counts'),
    path('queue/<str:subject>/<str:pk>/', views.ReviewDetailView.as_view(), name='kyc_review'),
    path('queue/<str:subject>/<str:pk>/decide/', views.ReviewDecisionView.as_view(), name='kyc_decide'),
]
