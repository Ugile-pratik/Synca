from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin

from .models import Bed, Booking, EmailVerificationCode, PG, Review, Room, User


@admin.register(User)
class CustomUserAdmin(BaseUserAdmin):
	list_display = ('username', 'email', 'user_type', 'gender', 'age', 'is_staff')
	list_filter = BaseUserAdmin.list_filter + ('user_type', 'gender')
	fieldsets = BaseUserAdmin.fieldsets + (
		('Additional Information', {'fields': ('user_type', 'age', 'occupation', 'gender', 'contact_number')}),
	)
	add_fieldsets = BaseUserAdmin.add_fieldsets + (
		(
			'Additional Information',
			{
				'classes': ('wide',),
				'fields': ('user_type', 'age', 'occupation', 'gender', 'contact_number'),
			},
		),
	)


@admin.register(PG)
class PGAdmin(admin.ModelAdmin):
	list_display = ('pg_name', 'owner', 'pg_type', 'area')
	list_filter = ('pg_type', 'area')
	search_fields = ('pg_name', 'area', 'owner__username', 'owner__email')


@admin.register(EmailVerificationCode)
class EmailVerificationCodeAdmin(admin.ModelAdmin):
	list_display = ('email', 'purpose', 'attempts', 'max_attempts', 'expires_at', 'used_at', 'invalidated_at', 'created_at')
	list_filter = ('purpose',)
	search_fields = ('email', 'user__username')
	readonly_fields = ('code_hash', 'created_at', 'expires_at', 'used_at', 'invalidated_at')


admin.site.register(Room)
admin.site.register(Bed)
admin.site.register(Booking)
admin.site.register(Review)
